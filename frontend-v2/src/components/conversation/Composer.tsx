"use client";

/**
 * The message field. Send and Stop share one place: Stop while anything of the
 * chat works and nothing is typed, Send as soon as there is something to send —
 * it then waits its turn, and Stop moves into the line above the field. While a
 * question is open the line says what the text would be, and only a text begun
 * after the question is its answer by itself (`TextFor`). Model, effort and
 * context show what the harness confirmed.
 */
import { useEffect, useId, useLayoutEffect, useRef, useState, type ClipboardEvent, type KeyboardEvent, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconAlertCircle, IconArrowUp, IconClockUp, IconFile, IconListCheck, IconPlayerStopFilled, IconPlus, IconRefresh, IconX } from "@tabler/icons-react";
import { answeredHere } from "@/hooks/useSteadyTap";
import { Button } from "@/components/foundation/Button";
import { LiveDot, Spinner } from "@/components/foundation/Indicators";
import { useNow } from "@/hooks/useNow";
import type { ChatSession, ChatSnapshot } from "@/lib/chatCore/session";
import { waitedFor } from "@/lib/chatCore/steps";
import { serverNow } from "@/lib/chatCore/transport";
import { cn } from "@/lib/utils";
import { findMentionToken, insertMention, mentionText, type MentionToken } from "@/components/chat/composer/fileMention";
import { CommandMenu, useCommands } from "./CommandMenu";
import { FileMention, useMentionFiles } from "./FileMention";
import { commandText, enterCompletes, findSlashToken, insertCommand, searchCommands, type SlashToken } from "./slashCommand";
import { LineButton } from "./LineButton";
import { DictationActions, DictationAnnounce, DictationLine, DictationRow, LiveMirror, MicButton, useLiveOn } from "./DictationBar";
import { browserPlatform } from "./dictationPlatform";
import { useDictation } from "./useDictation";
import { useSpeechPrefs } from "@/lib/speechPrefs";
import { usePhone } from "@/components/foundation/Overlay";
import { ComposerMenu, PlanPill } from "./ComposerMenu";
import { Model } from "./ModelRow";
import { usePlan, type Plan } from "./usePlan";
import type { Draft } from "./useDraft";
import { LocalPicture, isPicture } from "./Picture";
import { clock, fileReason } from "./format";
import { isForThisView } from "@/lib/chatCore/timeline";
import { isAnswerable, isDecidable } from "./PermissionCard";
import { freeField } from "./question";
import { DraftQuotes } from "./Quote";

const STROKE = 1.75;
const MAX_ROWS = 8;
/** Of the height in sight: a long text never pushes anything out of it. */
const MAX_SHARE = 0.35;
/** A second Esc within this time means it. */
const ESC_AGAIN_MS = 3_000;
/** Every part of the column stands by itself: which one gives way is decided
 *  among all of them, up to the header (`ConversationView`). */
const ROW = "mx-auto w-full max-w-[728px] px-4 md:px-6";
/** What closes with Esc before Stop is meant. */
const OPEN = "[role=dialog], [role=alertdialog], [role=menu], [role=listbox], [data-esc-open]";

/** `waited`: the time the operator took for a question is not the agent's. */
function WorkingFor({ since, waited, compacting }: { since: string; waited: number; /** Summarising the chat. */ compacting: boolean }) {
  const t = useTranslations("conversation.composer");
  useNow(1000);
  return <span className="tabular-nums">{t(compacting ? "compacting" : "working", { clock: clock(serverNow() - Date.parse(since) - waited) })}</span>;
}

/** A mouse or a trackpad: taking the focus opens no keyboard over the chat. */
const atDesk = () => window.matchMedia?.("(min-width: 768px) and (pointer: fine)").matches === true;

/**
 * What the typed text is while a question is open:
 * - `answer`: it was begun after the question, which takes free words;
 * - `choose`: it was begun before. Nobody may take it for an answer silently,
 *   so the operator says what it is;
 * - `blocked`: the question takes no free words, or there are files with it;
 * - `gone`: it was begun as an answer, and its question is not open any more.
 *   It does not become a message by itself either.
 */
type TextFor = "answer" | "choose" | "blocked" | "gone";
type Gone = "answered" | "changed" | "closed";

interface StatusProps {
  onOpen: () => Promise<void>;
  /** How long nothing was heard: one value for the whole view. */
  quiet: number | null;
  chat: ChatSnapshot;
  text: TextFor | null;
  /** What became of the question the text was an answer to. */
  gone: Gone;
  /** The question that is open takes these words. */
  canAnswer: boolean;
  asks: boolean;
  /** The agent waits for something this view cannot answer. */
  elsewhere: "waitsAllow" | "waitsPermission" | null;
  onAnswer: () => void;
  /** Sends the text as a message instead; missing while it cannot go out. */
  onSkip: (() => void) | null;
  /** Skipping stops the agent (at a plan). */
  skipStops: boolean;
  /** Stop has no place in the field right now. */
  stopHere: boolean;
  mayStop?: boolean;
  /** Esc was pressed, and there is something to lose. */
  escAgain?: boolean;
  onStop: () => void;
}

/** The chat's program does not start: when it is tried again. In minutes, so that
 *  the words do not change under a screen reader's voice. */
function NotOpen({ nextTry, onTry }: { nextTry: string | null; /** The server can try at once. */ onTry: (() => Promise<void>) | null }) {
  const t = useTranslations("conversation.notOpen");
  useNow(5_000);
  const at = Date.parse(nextTry ?? "");
  const left = at - serverNow();
  const [asked, setAsked] = useState(false);
  const words = <span className="min-w-0 flex-1 @max-[16rem]:basis-full">{Number.isNaN(at) ? t("waits") : left <= 0 ? t("now") : left < 60_000 ? t("soon") : t("later", { minutes: Math.round(left / 60_000) })}</span>;
  if (!onTry || !(left > 0)) return words;
  return (
    <>
      {words}
      <LineButton className="shrink-0" disabled={asked} onClick={() => {
        setAsked(true);
        void onTry().finally(() => setAsked(false));
      }}>{t("tryNow")}</LineButton>
    </>
  );
}

/** Above the field while anything of the chat works, also when the answer is
 *  finished and only a helper works on. Silent while the connection is gone:
 *  the strip under the header says what is known then. */
function Status({ chat, quiet, text, gone, canAnswer, asks, elsewhere, onAnswer, onSkip, skipStops, stopHere, mayStop = true, escAgain, onStop, onOpen }: StatusProps) {
  const t = useTranslations("conversation");
  const { since, waiting, helpers, work, working } = chat.timeline;
  const notOpen = chat.store.state?.notOpen ?? null;
  const stopUnconfirmed = chat.timeline.stopUnconfirmed || chat.stopOpen !== null;
  if (text !== "gone" && !chat.stopHeld) {
    if (chat.link.kind !== "ok" && chat.link.kind !== "back") return null;
    if (working === "no" && !stopUnconfirmed && !notOpen) return null;
  }
  const stop = mayStop && !chat.stopHeld && (stopHere || stopUnconfirmed) ? (
    <span className="sticky top-0 z-10 ml-auto shrink-0 bg-ui-background @max-[16rem]:-order-1">
      <LineButton disabled={chat.stopping !== null || !work} onClick={onStop}>{chat.stopping ? <Spinner /> : <IconPlayerStopFilled aria-hidden className="size-3" />}{t(chat.stopping ? "composer.stopping" : stopUnconfirmed ? "composer.stopAgain" : "composer.stop")}</LineButton>
    </span>
  ) : null;
  const waited = chat.timeline.items.reduce((n, i) => (i.type === "turn" && i.turn?.status === "running" ? n + waitedFor(i.steps, serverNow()) : n), 0);
  let line: ReactNode;
  const saysSo = chat.timeline.items.some((i) => i.type === "message" && (i.status.kind === "accepted" || i.status.kind === "starting"));
  if (chat.stopHeld && text !== "gone") line = <span className="min-w-0 flex-1">{t("composer.stopHeld")}</span>;
  else if (escAgain) line = <span className="min-w-0 flex-1">{t("composer.escAgain")}</span>;
  else if (stopUnconfirmed && text !== "gone") line = <><IconAlertCircle aria-hidden className="size-3.5 shrink-0" stroke={STROKE} /><span className="min-w-0 flex-1">{t(chat.timeline.stopUnconfirmed ? "turn.stopUnconfirmed" : "composer.stopOpen")}</span></>;
  else if (text) line = <span className="min-w-0 flex-1">{text === "gone" ? t(`composer.gone.${gone}`) : t(`composer.${{ answer: "isAnswer", choose: "begunBefore", blocked: "waitsAbove" }[text]}`)}</span>;
  else if (elsewhere) line = <span className="min-w-0 flex-1">{t(`composer.${elsewhere}`)}</span>;
  else if (notOpen) line = <NotOpen nextTry={notOpen.nextTry} onTry={chat.store.state?.capabilities?.open && mayStop ? onOpen : null} />;
  // The message that waits for its first word says it already, right above.
  else if (chat.timeline.unheard && saysSo) line = null;
  else if (working === "unknown") line = <span className="min-w-0 flex-1">{t(chat.timeline.unheard ? "composer.unheard" : "composer.silent")}</span>;
  // Hidden for a while: what it was then is no news.
  else if (chat.rereading) line = null;
  else if (quiet !== null) line = <span className="min-w-0 flex-1">{t("composer.quiet", { seconds: quiet })}</span>;
  else {
    // While a stop is under way nothing claims the summary any more.
    const compacting = !!since && chat.timeline.compacting && chat.stopping === null;
    line = <span className="flex min-w-0 flex-1 items-center gap-2">{waiting ? t("composer.waiting") : <><LiveDot className="size-1.5" tone={compacting ? "info" : "primary"} />{since ? <WorkingFor since={since} waited={waited} compacting={compacting} /> : helpers ? t("composer.background", { count: helpers }) : t("turn.working")}</>}</span>;
  }
  const choices = !!text && (!stopUnconfirmed || text === "gone");
  if (!line && !stop && !choices) return null;
  // With a very large font and a keyboard open there is room for the choices or
  // for the sentence above them. The buttons say it as well: they stay.
  // With a very large font the words take the whole width. What the screen has
  // no room for scrolls here: the conversation keeps its place, and Stop stays
  // on top, always in sight.
  return (
    <div className={cn(ROW, "@container flex min-h-8 shrink flex-col")}>
      <div data-region="working" role={text || stopUnconfirmed || escAgain || chat.stopHeld || notOpen ? "status" : undefined} className={cn("flex min-h-8 flex-wrap items-center gap-x-2 overflow-y-auto px-2 pt-0.5 pb-2 text-xs @max-[16rem]:px-0 md:px-1", choices && "[@container_view_(max-height:20rem)]:pb-0.5", waiting || stopUnconfirmed || notOpen || text === "gone" ? "text-ui-warn" : "text-ui-muted-foreground", waiting && !text && "font-medium")}>
        <div className={cn("flex min-w-0 flex-1 items-center gap-2 @max-[16rem]:flex-wrap", stop && "@max-[16rem]:basis-full", choices && "[@container_view_(max-height:20rem)]:sr-only")}>{line}</div>
        {stop}
        {choices ? (
          <div className="flex min-w-0 basis-full flex-wrap items-center gap-1.5 [@container_view_(max-height:20rem)]:gap-0.5 [@container_view_(max-height:20rem)]:[&_button]:py-0.5 [@container_view_(max-height:20rem)]:[&_button]:text-xs">
            {text === "choose" || (text === "gone" && canAnswer) ? <LineButton variant="outline" onClick={onAnswer}>{t("composer.sendAsAnswer")}</LineButton> : null}
            {onSkip ? <LineButton variant="outline" onClick={onSkip}>{t(!asks ? "composer.justMessage" : skipStops ? "composer.stopAndSend" : text === "blocked" ? "composer.skipAndSend" : "composer.asMessage")}</LineButton> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

function Files({ draft, chat }: { draft: Draft; chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  if (!draft.files.length) return null;
  return (
    <div className="flex max-h-[30dvh] flex-col gap-1.5 overflow-y-auto px-3 pt-3">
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

function PlanSwitch({ plan }: { plan: Plan }) {
  const t = useTranslations("conversation.composer");
  const modes = useTranslations("chat.mode");
  return (
    <Button variant="ghost" size="sm" className="@max-[10rem]:px-0 @max-[10rem]:touch:px-0" aria-pressed={plan.on} title={plan.known ? t(plan.on ? "planOn" : "planOff") : undefined} disabled={plan.disabled} onClick={plan.toggle}>
      {plan.asking ? <Spinner className="size-3" /> : <IconListCheck aria-hidden className="hidden @max-[27rem]:block" stroke={STROKE} />}
      <span className="@max-[27rem]:sr-only">{modes("plan")}</span>
    </Button>
  );
}

/** Said the first time plan mode is on, on this device. */
function PlanHint({ session, chat }: { session: ChatSession; chat: ChatSnapshot }) {
  const t = useTranslations("conversation");
  const close = useTranslations("common");
  if (chat.told.plan || chat.store.state?.mode?.value !== "plan") return null;
  return (
    <div role="status" data-region="plan-hint" className="flex shrink-0 items-center gap-2 px-2 text-xs text-ui-muted-foreground md:px-1">
      <span className="min-w-0 flex-1">{t("composer.planOn")}</span>
      <Button variant="ghost" size="icon-sm" aria-label={close("close")} onClick={() => session.setTold("plan")}><IconX aria-hidden stroke={STROKE} /></Button>
    </div>
  );
}

/** What stands unsent in another tab that is open. */
function OtherDraft({ draft }: { draft: Draft }) {
  const t = useTranslations("conversation");
  const close = useTranslations("common");
  const { other } = draft;
  if (!other) return null;
  // Nothing typed yet: the quote says what it is.
  const words = other.text.trim() || other.quotes?.[0]?.trim() || "";
  return (
    <div role="status" data-region="other-draft" className="flex shrink-0 items-center gap-2 px-2 text-xs text-ui-muted-foreground md:px-1">
      <span className="line-clamp-2 min-w-0 flex-1">{words ? t("draft.other", { text: words.slice(0, 120) }) : t("draft.otherFiles")}</span>
      <LineButton onClick={draft.takeOther}>{t("draft.take")}</LineButton>
      <Button variant="ghost" size="icon-sm" aria-label={close("close")} onClick={draft.dismissOther}><IconX aria-hidden stroke={STROKE} /></Button>
    </div>
  );
}

export function Composer({ session, chat, quiet, draft }: { session: ChatSession; chat: ChatSnapshot; quiet: number | null; draft: Draft }) {
  const t = useTranslations("conversation");
  const field = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const mentionListId = useId();
  const commandListId = useId();
  const [mention, setMention] = useState<MentionToken | null>(null);
  const [mentionIndex, setMentionIndex] = useState(0);
  const [mentionPicked, setMentionPicked] = useState(false);
  /** Closed by Escape: the word that starts there, whatever becomes of it.
   *  Closed by a choice: only as long as it is exactly the chosen word. */
  const mentionDone = useRef<{ start: number; word: string | null } | null>(null);
  const [command, setCommand] = useState<SlashToken | null>(null);
  const [commandIndex, setCommandIndex] = useState(0);
  const [commandPicked, setCommandPicked] = useState(false);
  /** The same for a `/` command: Esc closes the word, a choice only its own. */
  const commandDone = useRef<{ start: number; word: string | null } | null>(null);
  const caretAtRef = useRef<number | null>(null);
  const [answering, setAnswering] = useState(false);
  const phone = usePhone();
  const plan = usePlan(session, chat);
  /** How much of the page is in sight: the keyboard takes its part. */
  const [inSight, setInSight] = useState(0);
  useEffect(() => {
    const view = window.visualViewport ?? window;
    const measure = () => setInSight(window.visualViewport?.height ?? window.innerHeight);
    view.addEventListener("resize", measure);
    return () => view.removeEventListener("resize", measure);
  }, []);
  /** Lines of the text are above the field's edge. */
  const [above, setAbove] = useState(false);
  const { work, items } = chat.timeline;
  const runs = chat.timeline.since !== null;
  const can = chat.store.state?.capabilities;
  const something = draft.text.trim() !== "" || draft.files.length > 0 || draft.quotes.length > 0;
  const stopping = work !== null && chat.stopping === work;
  const locked = runs && can?.queue === "no";

  // An open question comes first. What this view cannot answer is said, but it
  // is no reason to hold a text back.
  const open = items.flatMap((i) => (i.type === "turn" ? i.waiting : []));
  const ask = open.find((w) => isAnswerable(w.request)) ?? null;
  const free = ask && draft.files.length === 0 ? freeField(ask.request) : null;
  /** The question the text in the field was begun for. */
  const { aim, setAim, clear } = draft;
  const aimed = aim && chat.store.loaded ? [...chat.store.entries.values()].find((e) => e.key === aim.key)?.event : null;
  const meant = !!ask && aim?.key === ask.key && aim.fingerprint === (ask.request.fingerprint ?? null);
  const lost = !!aim && chat.store.loaded && !meant;
  const gone: Gone = ask && aim?.key === ask.key ? "changed" : aimed?.kind === "request" && aimed.status === "answered" ? "answered" : "closed";
  const isFor: TextFor | null = !something ? null : lost ? "gone" : !ask ? null : !free ? "blocked" : meant && aim?.sure ? "answer" : "choose";
  // While an answer is under way its question goes: the line stands as it was.
  const stands = useRef(isFor);
  if (!answering) stands.current = isFor;
  const textFor = stands.current;
  // A quote begins the text as well: what was quoted before is not the answer by itself.
  const type = (next: string) => {
    if (!next.trim() && !draft.quotes.length) setAim(null);
    else if (!draft.text.trim() && !draft.quotes.length) setAim(ask && free ? { key: ask.key, fingerprint: ask.request.fingerprint ?? null, sure: true } : null);
    draft.setText(next);
  };
  const speech = useSpeechPrefs();
  const dict = useDictation({
    scope: session,
    text: draft.text,
    put: (next, caret) => {
      caretAtRef.current = caret;
      type(next);
    },
    onLeave: draft.store,
    caret: () => field.current?.selectionStart ?? null,
    platform: browserPlatform,
    language: speech.language === "auto" ? null : speech.language,
    smooth: speech.smooth,
    provider: speech.recogniser,
  });
  const liveOn = useLiveOn(dict);
  const dictating = dict.state.kind === "recording" || dict.state.kind === "writing" || dict.state.kind === "kept";
  const {
    files: mentionFiles,
    status: mentionStatus,
    truncated: mentionTruncated,
    answeredQuery: mentionAnswered,
  } = useMentionFiles(session, mention ? mention.query : null);
  const mentionVisible = mention !== null;
  const mentionHighlight = Math.min(mentionIndex, Math.max(mentionFiles.length - 1, 0));
  const { commands, status: commandStatus } = useCommands(session, command !== null);
  const commandVisible = command !== null && !mentionVisible;
  const commandShown = command ? searchCommands(commands, command.query) : [];
  const commandHighlight = Math.min(commandIndex, Math.max(commandShown.length - 1, 0));

  const syncMention = (el: HTMLTextAreaElement) => {
    const caret = el.selectionStart ?? el.value.length;
    const token = el.selectionEnd === caret ? findMentionToken(el.value, caret) : null;
    const done = mentionDone.current;
    if (done && (token?.start !== done.start || (done.word !== null && el.value.slice(token.start, token.end) !== done.word))) mentionDone.current = null;
    const next = token && mentionDone.current === null ? token : null;
    if (next?.query !== mention?.query || next?.start !== mention?.start) {
      setMentionIndex(0);
      setMentionPicked(false);
    }
    setMention(next);
  };
  const selectMention = (file: { path: string }) => {
    if (!mention) return;
    const out = insertMention(draft.text, mention, file.path);
    // The caret may stand right behind the path: that word is done, not a new search.
    mentionDone.current = { start: mention.start, word: mentionText(file.path) };
    setMention(null);
    caretAtRef.current = out.caret;
    type(out.text);
  };
  const syncCommand = (el: HTMLTextAreaElement) => {
    const caret = el.selectionStart ?? el.value.length;
    const token = el.selectionEnd === caret ? findSlashToken(el.value, caret) : null;
    const done = commandDone.current;
    if (done && (token?.start !== done.start || (done.word !== null && el.value.slice(token.start, token.end) !== done.word))) commandDone.current = null;
    const next = token && commandDone.current === null ? token : null;
    if (next?.query !== command?.query || next?.start !== command?.start) {
      setCommandIndex(0);
      setCommandPicked(false);
    }
    setCommand(next);
  };
  const selectCommand = (picked: { name: string }) => {
    if (!command) return;
    const out = insertCommand(draft.text, command, picked.name);
    // The caret may stand right behind the name: that word is done, not a new search.
    commandDone.current = { start: command.start, word: commandText(picked.name) };
    setCommand(null);
    caretAtRef.current = out.caret;
    type(out.text);
  };
  /** The same list as after typing a "/": in front of what is written already. */
  const openCommands = () => {
    const el = field.current;
    if (!el) return;
    const begun = findSlashToken(draft.text, 1);
    commandDone.current = null;
    setMention(null);
    setCommandIndex(0);
    setCommandPicked(false);
    el.focus({ preventScroll: true });
    setCommand(begun ?? { start: 0, end: 1, query: "" });
    if (begun) return el.setSelectionRange(1, 1);
    caretAtRef.current = 1;
    type(`/${draft.text && !/^\s/.test(draft.text) ? " " : ""}${draft.text}`);
  };
  // The answer arrived, only its confirmation did not: the entry shows it.
  const arrived = aim ? chat.answered.get(aim.key) : undefined;
  /** What would go out: the quotes in front of the typed words. */
  const text = draft.message();
  useEffect(() => {
    if (arrived && Object.values(arrived).includes(text)) clear();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `clear` is new with every render
  }, [arrived, text]);

  const ready = something && !dict.busy && isForThisView(chat.store.state) && !draft.uploading && !draft.broken && !answering && chat.store.loaded && !chat.store.gone && !chat.store.state?.paused;
  const canSend = ready && (textFor === "answer" || (!textFor && !locked));
  /** The agent waits for something the field does not answer: a message is
   *  taken, but goes out later. */
  const later = canSend && !ask && open.length > 0;
  /** Nothing was ever said here: the greeting stands above. */
  const begins = chat.store.loaded && !items.length && !chat.outbox.length;
  const canStop = work !== null && can?.cancel !== "no";
  const here = chat.link.kind === "ok" || chat.link.kind === "back";
  // Once is enough: above the field it stands with what became of the first one.
  const showStop = canStop && !chat.stopHeld && !something && !((chat.timeline.stopUnconfirmed || chat.stopOpen !== null) && here);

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
    el.scrollTop = el.scrollHeight;
  }, [draft.returned]);
  useEffect(() => {
    const at = caretAtRef.current;
    if (at == null) return;
    caretAtRef.current = null;
    const el = field.current;
    if (!el) return;
    el.focus();
    el.setSelectionRange(at, at);
  }, [draft.text]);
  useEffect(() => {
    // Sent, cleared or taken back: the next "@" there is a new one.
    if (mentionDone.current && draft.text[mentionDone.current.start] !== "@") mentionDone.current = null;
    if (!mention) return;
    const word = draft.text.slice(mention.start, mention.end);
    if (draft.text[mention.start] !== "@" || mention.end > draft.text.length || /\s/.test(word) || !word.slice(1).startsWith(mention.query)) setMention(null);
  }, [draft.text, mention]);
  useEffect(() => {
    // The same for the `/` word: after sending, clearing or taking it back a new one begins.
    if (commandDone.current && draft.text[commandDone.current.start] !== "/") commandDone.current = null;
    if (!command) return;
    const word = draft.text.slice(command.start, command.end);
    if (draft.text[command.start] !== "/" || command.end > draft.text.length || /\s/.test(word) || !word.slice(1).startsWith(command.query)) setCommand(null);
  }, [draft.text, command]);

  useLayoutEffect(() => {
    const el = field.current;
    if (!el) return;
    // Its frame keeps its height while it is measured: else the conversation above
    // gets more room for a moment, and the browser scrolls it.
    const frame = el.parentElement!;
    frame.style.minHeight = `${frame.offsetHeight}px`;
    el.style.height = "auto";
    const line = parseFloat(getComputedStyle(el).lineHeight) || 24;
    const max = Math.max(line, Math.min(line * MAX_ROWS, (window.visualViewport?.height ?? window.innerHeight) * MAX_SHARE));
    el.style.height = `${Math.min(el.scrollHeight, max)}px`;
    el.style.overflowY = el.scrollHeight > max ? "auto" : "hidden";
    frame.style.minHeight = "";
    setAbove(el.scrollTop > 2);
  }, [draft.text, inSight, liveOn]);

  const answer = async () => {
    if (!ready || !ask || !free) return;
    setAnswering(true);
    session.sentHere();
    answeredHere();
    // The words stay in the field until the question has them.
    if (await session.answer(ask.key, "accept", { [free]: text }, ask.request.fingerprint)) {
      draft.clear();
      setMention(null);
      setCommand(null);
    }
    setAnswering(false);
  };
  const send = () => {
    if (!canSend) return;
    if (textFor === "answer") return void answer();
    session.send(text, draft.ready);
    setMention(null);
    setCommand(null);
    draft.clear();
  };
  /** Nobody has to answer: the question is dropped, the text is a message. */
  const skip = async () => {
    if (!ready) return;
    if (!ask) {
      session.send(text, draft.ready);
      setMention(null);
      setCommand(null);
      return draft.clear();
    }
    setAnswering(true);
    if (await session.answer(ask.key, "cancel", undefined, ask.request.fingerprint)) {
      session.send(text, draft.ready);
      setMention(null);
      setCommand(null);
      draft.clear();
    }
    setAnswering(false);
  };
  // The button that was tapped goes with its question: back to the field.
  const asked = open.length;
  const was = useRef(asked);
  useEffect(() => {
    if (asked < was.current && atDesk() && document.activeElement === document.body) field.current?.focus({ preventScroll: true });
    was.current = asked;
  }, [asked]);
  const stop = async () => {
    await session.cancel();
    if (atDesk()) field.current?.focus({ preventScroll: true });
  };
  // Esc: whatever is open closes itself first and keeps the key; then it is Stop.
  // With words in the field or a question open a reflex would cost something:
  // there the first one only says what the second does.
  const [escAsked, setEscAsked] = useState(false);
  useEffect(() => {
    if (!escAsked) return;
    const id = setTimeout(() => setEscAsked(false), ESC_AGAIN_MS);
    return () => clearTimeout(id);
  }, [escAsked]);
  const onEsc = useRef(() => {});
  useEffect(() => void (onEsc.current = () => {
    // What is open closes first: a recording is discarded before anything is stopped.
    if (dictating || dict.state.kind === "checking") return dict.discard();
    if (!canStop || chat.stopping) return;
    if ((something || open.length > 0) && !escAsked) return setEscAsked(true);
    setEscAsked(false);
    void stop();
  }));
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape" || e.repeat || e.isComposing || e.defaultPrevented || document.querySelector(OPEN)) return;
      onEsc.current();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  const onKeyDown = (e: KeyboardEvent) => {
    if (mentionVisible) {
      const n = mentionFiles.length;
      if (e.key === "ArrowDown" && n > 0) {
        e.preventDefault();
        setMentionPicked(true);
        setMentionIndex((i) => Math.min(i + 1, n - 1));
        return;
      }
      if (e.key === "ArrowUp" && n > 0) {
        e.preventDefault();
        setMentionPicked(true);
        setMentionIndex((i) => Math.max(i - 1, 0));
        return;
      }
      if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey && !e.nativeEvent.isComposing) {
        if (mentionAnswered !== mention.query) {
          // The list on screen answers an older search: taking a file from it
          // would insert the wrong one, and sending would cut the mention off.
          e.preventDefault();
          return;
        }
        if (n > 0 && (mention.query !== "" || mentionPicked)) {
          e.preventDefault();
          if (!e.repeat) selectMention(mentionFiles[mentionHighlight]);
          return;
        }
      }
      if (e.key === "Escape") {
        // Closes the list only; the typed "@…" stays.
        e.preventDefault();
        e.stopPropagation();
        mentionDone.current = { start: mention.start, word: null };
        setMention(null);
        return;
      }
    } else if (command !== null && !mentionVisible) {
      const n = commandShown.length;
      if (e.key === "ArrowDown" && n > 0) {
        e.preventDefault();
        setCommandPicked(true);
        setCommandIndex((i) => Math.min(i + 1, n - 1));
        return;
      }
      if (e.key === "ArrowUp" && n > 0) {
        e.preventDefault();
        setCommandPicked(true);
        setCommandIndex((i) => Math.max(i - 1, 0));
        return;
      }
      if ((e.key === "Enter" || e.key === "Tab") && !e.shiftKey && !e.nativeEvent.isComposing) {
        if (commandStatus !== "ready" && commandStatus !== "error") {
          // The list is still asking the program: Enter neither sends nor picks by guess.
          e.preventDefault();
          return;
        }
        if (n > 0 && (commandPicked || (e.key === "Tab" ? command.query !== "" : enterCompletes(command.query, commandShown[commandHighlight])))) {
          e.preventDefault();
          if (!e.repeat) selectCommand(commandShown[commandHighlight]);
          return;
        }
      }
      if (e.key === "Escape") {
        // Closes the list only; the typed "/…" stays.
        e.preventDefault();
        e.stopPropagation();
        commandDone.current = { start: command.start, word: null };
        setCommand(null);
        return;
      }
    }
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

  if (chat.store.state?.canSend === false) 
    return (
      <>
        <Status quiet={quiet} onOpen={session.openNow} chat={chat} text={null} gone="closed" canAnswer={false} asks={false} elsewhere={null} onAnswer={() => {}} onSkip={null} skipStops={false} stopHere={false} mayStop={false} onStop={() => {}} />
        <p className="shrink-0 px-2 py-4 pb-safe text-center text-sm text-ui-muted-foreground">{t("composer.readOnly")}</p>
      </>
    );

  return (
    <>
      <div className={cn(ROW, "min-h-0 shrink overflow-y-auto")}>
        <OtherDraft draft={draft} />
        <PlanHint session={session} chat={chat} />
      </div>
      <Status quiet={quiet} onOpen={session.openNow} chat={chat} text={textFor} gone={gone} canAnswer={!!free} asks={!!ask} elsewhere={ask || !open.length ? null : open.every((w) => isDecidable(w.request)) ? (something ? "waitsAllow" : null) : "waitsPermission"} onAnswer={() => void answer()} onSkip={ready ? () => void skip() : null} skipStops={!!ask?.request.plan_approval} stopHere={canStop && !showStop} escAgain={escAsked && canStop} onStop={() => void stop()} />
      <DictationLine dict={dict} row={ROW} />
      <div className={cn(ROW, "shrink-0 pb-safe md:mb-3")}>
      <div data-composer className="@container relative z-20 ui-focus-within rounded-xl max-md:rounded-3xl hairline bg-ui-card">
        <Files draft={draft} chat={chat} />
        <DraftQuotes quotes={draft.quotes} onRemove={draft.removeQuote} />
        {mentionVisible ? (
          <FileMention id={mentionListId} files={mentionFiles} status={mentionStatus} truncated={mentionTruncated} active={mentionHighlight} onHover={setMentionIndex} onSelect={selectMention} />
        ) : commandVisible && command ? (
          <CommandMenu id={commandListId} commands={commandShown} status={commandStatus} reported={commands.length > 0} active={commandHighlight} onHover={setCommandIndex} onSelect={selectCommand} />
        ) : null}
        {liveOn ? <LiveMirror dict={dict} maxRows={MAX_ROWS} className="block w-full px-4 pt-3.5 pb-2 text-base leading-normal text-ui-foreground" /> : null}
        <textarea
          ref={field}
          hidden={liveOn}
          rows={1}
          value={draft.text}
          onChange={(e) => {
            type(e.target.value);
            syncMention(e.target);
            syncCommand(e.target);
          }}
          onKeyDown={onKeyDown}
          onSelect={(e) => {
            syncMention(e.currentTarget);
            syncCommand(e.currentTarget);
          }}
          onBlur={() => {
            setMention(null);
            setCommand(null);
          }}
          onPaste={onPaste}
          onScroll={(e) => setAbove(e.currentTarget.scrollTop > 2)}
          aria-expanded={mentionVisible || commandVisible || undefined}
          aria-controls={mentionVisible ? mentionListId : commandVisible ? commandListId : undefined}
          aria-activedescendant={
            mentionVisible && mentionFiles.length > 0
              ? `${mentionListId}-option-${mentionHighlight}`
              : commandVisible && commandShown.length > 0
                ? `${commandListId}-option-${commandHighlight}`
                : undefined
          }
          aria-label={t(free && textFor !== "choose" && textFor !== "gone" ? "composer.answer" : "composer.placeholder")}
          placeholder={t(free && textFor !== "choose" && textFor !== "gone" ? "composer.answer" : begins ? "composer.placeholderEmpty" : "composer.placeholder")}
          className={cn("block w-full resize-none bg-transparent px-4 pt-3.5 pb-2 text-base leading-normal text-ui-foreground placeholder:text-ui-muted-foreground", above && "[mask-image:linear-gradient(to_bottom,transparent,black_2rem)]")}
        />
        <DictationAnnounce dict={dict} />
        <DictationRow dict={dict} />
        <div className="flex items-center gap-0.5 px-1.5 pb-1.5 md:px-2 md:pb-2">
          <input ref={picker} type="file" multiple hidden onChange={(e) => {
            draft.attach([...(e.target.files ?? [])]);
            e.target.value = "";
          }} />
          {phone && !dictating ? (
            <ComposerMenu onAttach={can?.attachments?.length === 0 ? undefined : () => picker.current?.click()} onCommands={openCommands} plan={plan} />
          ) : can?.attachments?.length === 0 ? null : (
            <Button variant="ghost" size="icon" aria-label={t("composer.attach")} title={t("composer.attach")} onClick={() => picker.current?.click()}><IconPlus aria-hidden stroke={STROKE} /></Button>
          )}
          {dictating ? (
            <>
              <span className="flex-1" />
              <DictationActions dict={dict} />
            </>
          ) : (
            <>
          {!plan ? null : !phone ? <PlanSwitch plan={plan} /> : plan.on ? <PlanPill plan={plan} /> : null}
          <Model session={session} chat={chat} tight={!!plan?.on} />
          <span className="flex-1" />
          <MicButton dict={dict} />
          {showStop ? (
            <Button variant="ghost" size="icon" aria-label={t(stopping ? "composer.stopping" : "composer.stop")} title={t("composer.stop")} disabled={stopping} onClick={() => void stop()} className="rounded-full border border-ui-foreground/30 text-ui-foreground">
              {stopping ? <Spinner /> : <IconPlayerStopFilled aria-hidden className="size-3.5" />}
            </Button>
          ) : (
            <Button variant={canSend && !later ? "primary" : "secondary"} size="icon" aria-label={t(later ? "composer.sendLater" : "composer.send")} title={t(later ? "composer.sendLater" : "composer.send")} disabled={!canSend} onClick={send} className={cn("rounded-full", !canSend && "bg-ui-muted text-ui-muted-foreground disabled:opacity-100")}>
              {answering ? <Spinner /> : later ? <IconClockUp aria-hidden stroke={STROKE} /> : <IconArrowUp aria-hidden stroke={2} />}
            </Button>
          )}
            </>
          )}
        </div>
      </div>
      </div>
    </>
  );
}
