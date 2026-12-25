"use client";

import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useLocale, useTranslations } from "next-intl";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Hand, MoreHorizontal, Plus, SquarePen } from "lucide-react";
import { api, type RecordChat } from "@/lib/api";
import { CHATS_HREF } from "@/lib/appStart";
import { CORE_VIEW_PATH } from "@/lib/chatDoor";
import { chatEntryHref } from "@/lib/chatHistory";
import { ModelTile } from "@/components/shared/ModelTile";
import { chatRowTime, liftWaiting, rowMeta, splitYesterday, waitedMinutes, type ChatListEntry, type ChatListSections, type ChatListState } from "@/lib/chatList";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { useNotificationStore } from "@/lib/store";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";
import { RenameChatDialog } from "./RenameChatDialog";
import { useRecentChats } from "@/hooks/useRecentChats";
import { activeChatKey, useChatList, useOpenChat } from "./useChatList";
import { ChatLiveLine } from "./ChatLiveLine";
import { useLiveSteps, useLiveWaiting } from "./useLiveSteps";
import type { LiveLine } from "@/lib/liveStep";
import {
  ChatRowMenu,
  ChatUndoToast,
  prefersSheet,
  showUndoToast,
  useIsToastHost,
  useLongPress,
  type RowAction,
  type RowMenuKind,
} from "./ChatRowMenu";

// "New chat" and the full list ("All chats"): defined in lib/chatLinks.ts
// (dependency-free, so the Cmd-K command registry can use them too).
import { ALL_CHATS_HREF, NEW_CHAT_HREF } from "@/lib/chatLinks";
export { ALL_CHATS_HREF, NEW_CHAT_HREF };

/** One muted dot for state, nothing at all for a quiet chat; a hollow grey
 *  ring for an agent whose session is not running (user test 21.11.2026). */
/** A hollow ring for an agent whose session is not running; the row says
 *  working / needs you in words (template 24.12.2026). */
function StateDot({ state, label }: { state: ChatListState; label: string }) {
  if (state !== "off") return null;
  return (
    <span
      role="img"
      aria-label={label}
      data-state={state}
      className="w-1.5 h-1.5 rounded-full shrink-0 border border-ui-dim"
    />
  );
}

/** What the row menu needs to know about one row (null = no menu). */
export type RowMenuSpec = {
  kind: RowMenuKind;
  /** The chat record id the actions write to (groups: the group id). */
  targetId: string;
  pinned: boolean;
  /** The agent's name — the "clear history" question of its main chat. */
  mainName?: string;
};

/** The record chat facts the list applies on top of `useChatList`. */
type RecordFacts = Pick<RecordChat, "id" | "legacyAgentId" | "agentDefault" | "pinned">;

export type ChatListView = ChatListSections & { pinned: ChatListEntry[]; menus: Map<string, RowMenuSpec> };

/**
 * Puts the record's own facts on the rows: a pinned chat moves into the
 * "Pinned" section on top (a chat waiting for the operator stays in
 * "Waiting for you" — attention first), and every row the operator can act
 * on gets its menu: further chats (all actions), an agent's own chat — the
 * agent row, or its row among the chats of the core — through its default chat (pin and clear history — never rename or delete: its record
 * title is the agent's name frozen at creation, so the row keeps showing
 * `agent.name`),
 * groups (rename, archive). Heads get none. Without the record (flag
 * off) only groups have a menu; a viewer who is no admin gets the record
 * menus not at all (the writes are admin-only).
 */
export function applyRecordFacts(
  sections: ChatListSections,
  recordChats: readonly RecordFacts[],
  { canWriteRecord }: { canWriteRecord: boolean },
): ChatListView {
  const byId = new Map(recordChats.map((c) => [c.id, c] as const));
  const defaults = new Map(
    recordChats.filter((c) => c.agentDefault && c.legacyAgentId).map((c) => [c.legacyAgentId as string, c] as const),
  );
  const menus = new Map<string, RowMenuSpec>();
  const recordOf = (e: ChatListEntry): RecordFacts | undefined => {
    if (e.chatId) return byId.get(e.chatId);
    if (e.kind === "agent") return defaults.get(e.id);
    return undefined;
  };
  const decorate = (e: ChatListEntry): ChatListEntry => {
    if (e.kind === "group") {
      menus.set(e.key, { kind: "group", targetId: e.id, pinned: false });
      return e;
    }
    const rec = recordOf(e);
    if (!rec || !canWriteRecord || e.kind !== "agent") return e;
    if (e.chatId && !rec.agentDefault) {
      menus.set(e.key, { kind: "further", targetId: rec.id, pinned: rec.pinned });
      return e;
    }
    menus.set(e.key, { kind: "main", targetId: rec.id, pinned: rec.pinned, mainName: e.title });
    return e;
  };
  const isPinned = (e: ChatListEntry) => recordOf(e)?.pinned === true;
  const pinned: ChatListEntry[] = [];
  const rest = (list: ChatListEntry[]) =>
    list.filter((e) => {
      if (!isPinned(e)) return true;
      pinned.push(e);
      return false;
    });
  const today = rest(sections.today).map(decorate);
  const earlier = rest(sections.earlier).map(decorate);
  return {
    waiting: sections.waiting.map(decorate),
    pinned: pinned.map(decorate),
    today,
    earlier,
    menus,
  };
}

const Row = memo(function Row({
  entry,
  active,
  onNavigate,
  menu,
  onAction,
  live,
}: {
  entry: ChatListEntry;
  /** What the agent does now (the row's second line); none = a quiet row. */
  live?: LiveLine;
  active: boolean;
  onNavigate?: () => void;
  menu?: RowMenuSpec;
  onAction: (entry: ChatListEntry, spec: RowMenuSpec, action: RowAction) => void;
}) {
  const t = useTranslations("cockpit");
  const locale = useLocale();
  const time = chatRowTime(entry.at, locale);
  const [open, setOpen] = useState<null | "menu" | "sheet">(null);
  const moreRef = useRef<HTMLButtonElement>(null);
  const label = entry.ordinal ? t("furtherChat", { name: entry.title, n: entry.ordinal }) : entry.title;
  const meta = rowMeta(entry);
  const waited = waitedMinutes(entry.waitingSince);
  // A row with a live line works: its state label says so (the line itself is hidden from screen readers).
  const state = live && entry.state !== "waiting" ? "working" : entry.state;
  // The right side says "working" or "compacting". The second line adds the step
  // when there is one to name, and else stays what it is on a quiet row.
  const compacting = live?.step?.kind === "compact";
  const step = live?.step && !compacting ? live : undefined;
  // The "…" may lie over the time, never over the word that says what the chat does.
  const makesRoom = state === "working" || !time;
  const close = useCallback(() => setOpen(null), []);
  const longPress = useLongPress(() => menu && setOpen("sheet"));
  return (
    <li className="group relative">
      <Link
        href={entry.href}
        onClick={onNavigate}
        aria-current={active ? "page" : undefined}
        data-testid="chat-list-row"
        data-chat={entry.key}
        onKeyDown={
          menu
            ? (e) => {
                // The keyboard way in (besides Tab to "…"): the context menu
                // key or Shift+F10, as on any desktop list.
                if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) {
                  e.preventDefault();
                  setOpen(prefersSheet() ? "sheet" : "menu");
                }
              }
            : undefined
        }
        {...(menu ? longPress : {})}
        className={`flex items-center gap-3 min-h-[50px] touch:min-h-[60px] px-2 rounded-lg transition-colors hover:bg-ui-muted/70 select-none [-webkit-touch-callout:none] ${
          // The "…" sits over the time; a row that shows no time makes room
          // for it while it shows. On touch devices (no hover) the "…" shows
          // on every row, so the row always makes room and the time stays
          // visible left of it.
          menu
            ? `[@media(hover:none)]:pr-12 ${
                makesRoom ? (active || open ? "pr-12" : "md:group-hover:pr-12 md:group-focus-within:pr-12") : ""
              }`
            : ""
        }`}
        style={active ? { background: "var(--ui-muted)" } : undefined}
      >
        <ModelTile model={entry.model} />
        <span className="flex-1 min-w-0 flex flex-col">
          <span className="truncate text-sm text-ui-foreground">{label}</span>
          {state === "waiting" ? (
            <span className="mt-px flex items-center gap-1.5 truncate text-xs text-ui-foreground/85" data-testid="chat-row-needs" data-state="waiting">
              <Hand aria-hidden size={12} strokeWidth={1.75} className="shrink-0 text-ui-warn" />
              <span className="truncate">{waited ? t("needsYouFor", { n: waited }) : t("needsYou")}</span>
            </span>
          ) : step ? (
            <ChatLiveLine line={step} />
          ) : meta ? (
            <span className="mt-px truncate text-xs text-ui-muted-foreground" data-testid="chat-row-meta">
              {meta}
            </span>
          ) : null}
        </span>
        {state === "off" && <StateDot state="off" label={t("stateOff")} />}
        {state === "working" ? (
          <span className="shrink-0 flex items-center gap-1.5 text-xs text-ui-muted-foreground" data-testid="chat-row-working" data-state="working">
            <span aria-hidden className="relative inline-flex size-1.5 shrink-0">
              <span className={`absolute inset-0 rounded-full ${compacting ? "bg-ui-info" : "bg-ui-primary"} animate-ping opacity-60 motion-reduce:animate-none`} />
              <span className={`relative size-full rounded-full ${compacting ? "bg-ui-info" : "bg-ui-primary"}`} />
            </span>
            {t(compacting ? "stateCompacting" : "stateWorking")}
          </span>
        ) : time && (
          <span
            className={`shrink-0 text-xs tabular-nums text-ui-dim ${menu ? "md:group-hover:invisible md:group-focus-within:invisible" : ""} ${
              menu && (active || open) ? "invisible [@media(hover:none)]:visible" : ""
            }`}
          >
            {time}
          </span>
        )}
      </Link>
      {menu && (
        <>
          {/* "…": on hover / focus on the desktop; always on the open row.
              On touch devices (no hover) always on every row: without hover
              there is no other visible way to rename, pin, archive or delete
              a chat without opening it first (the long press still works,
              but nobody can see it). */}
          <button
            ref={moreRef}
            type="button"
            data-testid="chat-row-more"
            aria-haspopup="menu"
            aria-expanded={open !== null}
            aria-label={t("chatRowMenu", { name: label })}
            onClick={() => setOpen((o) => (o ? null : prefersSheet() ? "sheet" : "menu"))}
            className={`absolute inset-y-0 right-0 flex items-center justify-center w-12 rounded-lg cursor-pointer transition-colors hover:bg-ui-muted focus-visible:opacity-100 ${
              active || open
                ? "opacity-100"
                : // Hidden = not tappable either: on the phone a tap on the
                  // right end of a row must open the chat, not a menu —
                  // except on touch devices, where the "…" is always shown
                  // and the row leaves room for it.
                  "opacity-0 pointer-events-none [@media(hover:none)]:opacity-100 [@media(hover:none)]:pointer-events-auto md:group-hover:opacity-100 md:group-hover:pointer-events-auto md:group-focus-within:opacity-100 md:group-focus-within:pointer-events-auto"
            }`}
            style={{ color: open ? "var(--ui-foreground)" : "var(--ui-muted-foreground)" }}
          >
            <MoreHorizontal size={16} aria-hidden />
          </button>
          <ChatRowMenu
            open={open !== null}
            sheet={open === "sheet"}
            anchor={moreRef.current}
            title={label}
            kind={menu.kind}
            pinned={menu.pinned}
            onClose={close}
            onAction={(action) => onAction(entry, menu, action)}
          />
        </>
      )}
    </li>
  );
});

function Section({
  label,
  entries,
  activeKey,
  onNavigate,
  testId,
  menus,
  onAction,
  live,
  action = null,
  count = false,
}: {
  label: string;
  /** Show how many rows the section has beside its label ("Waiting for you"). */
  count?: boolean;
  live: ReadonlyMap<string, LiveLine>;
  /** Stands at the right end of the section label (the overview's "+"). */
  action?: ReactNode;
  entries: ChatListEntry[];
  activeKey: string | null;
  onNavigate?: () => void;
  testId: string;
  menus: Map<string, RowMenuSpec>;
  onAction: (entry: ChatListEntry, spec: RowMenuSpec, action: RowAction) => void;
}) {
  if (entries.length === 0) return null;
  // Sentence case in the list's own type (template 24.12.2026), not a mono
  // mark; "Waiting for you" carries its number beside it.
  const heading = (
    <h3 className="flex items-center gap-2 px-2 pt-4 touch:pt-5 pb-1 text-xs font-medium text-ui-muted-foreground">
      {label}
      {count && (
        <span
          data-testid="chat-section-count"
          className="rounded-[5px] bg-ui-warn/15 px-1.5 text-ui-warn tabular-nums"
        >
          {entries.length}
        </span>
      )}
    </h3>
  );
  return (
    <section data-testid={testId} aria-label={label} className="flex flex-col">
      {action ? (
        <div className="flex items-center justify-between">
          {heading}
          {action}
        </div>
      ) : (
        heading
      )}
      <ul className="flex flex-col">
        {entries.map((e) => (
          <Row
            key={e.key}
            entry={e}
            active={e.key === activeKey}
            onNavigate={onNavigate}
            menu={menus.get(e.key)}
            onAction={onAction}
            live={live.get(e.key)}
          />
        ))}
      </ul>
    </section>
  );
}

/**
 * The chat list of the shell — the same list in the phone's overview and in the
 * desktop column (operator decision 2026-11-18, variant A's menu):
 * "Waiting for you", "Pinned", "Today", "Earlier". A calm list: title and
 * time, one muted dot for state, no boxes and no runtime badges. The caller
 * puts "New chat" (NewChatLink) and its menu above it (29.11.2026).
 */
const RECORD_KEY = ["chat-record", "chats"] as const;
const TITLE_MAX = 200;

/** The row actions: menu choice → API, with the list updated at once. */
export function useRowActions(activeKey: string | null) {
  const t = useTranslations("cockpit");
  const qc = useQueryClient();
  const router = useRouter();
  const [confirm, setConfirm] = useState<{ entry: ChatListEntry; spec: RowMenuSpec } | null>(null);
  const [rename, setRename] = useState<{ entry: ChatListEntry; spec: RowMenuSpec } | null>(null);
  const [clearing, setClearing] = useState<{ entry: ChatListEntry; spec: RowMenuSpec } | null>(null);

  // Read at call time: the store is only needed when something failed.
  const failed = useCallback(
    () => useNotificationStore.getState().addNotification({ type: "error", message: t("chatRowFailed"), persistent: false }),
    [t],
  );
  const refresh = useCallback(() => {
    void qc.invalidateQueries({ queryKey: RECORD_KEY });
    void qc.invalidateQueries({ queryKey: ["groups"] });
  }, [qc]);
  /** Optimistic edit of the cached record list (the list re-reads it after). */
  const patchRecord = useCallback(
    (id: string, change: ((c: RecordChat) => RecordChat | null)) => {
      qc.setQueryData<{ chats: RecordChat[]; enabled?: boolean }>(RECORD_KEY, (old) =>
        old && Array.isArray(old.chats)
          ? { ...old, chats: old.chats.flatMap((c) => (c.id === id ? (change(c) ?? []) : [c])) }
          : old,
      );
    },
    [qc],
  );
  /** A removed row that was open: go to the chat list, from an old chat to
   *  its agent's own one.
   *  Returns the undo's way back: into the chat again once it is restored. */
  const leaveIfOpen = useCallback(
    (entry: ChatListEntry): (() => void) => {
      if (entry.key !== activeKey || entry.kind !== "agent") return () => {};
      router.replace(entry.href.startsWith(`${CORE_VIEW_PATH}?`) ? CHATS_HREF : chatEntryHref("agent", entry.id));
      return () => router.replace(entry.href);
    },
    [activeKey, router],
  );

  const run = useCallback(
    async (entry: ChatListEntry, spec: RowMenuSpec, action: RowAction) => {
      if (action === "rename") return setRename({ entry, spec });
      if (action === "delete") return setConfirm({ entry, spec });
      if (action === "clear") return setClearing({ entry, spec });
      try {
        if (spec.kind === "group") {
          if (action !== "archive") return;
          await api.groups.archive(spec.targetId);
          refresh();
          showUndoToast(t("chatRowArchived"), () => {
            api.groups.unarchive(spec.targetId).then(refresh, failed);
          });
          return;
        }
        if (action === "pin" || action === "unpin") {
          const pinned = action === "pin";
          patchRecord(spec.targetId, (c) => ({ ...c, pinned }));
          await api.chatRecord.updateChat(spec.targetId, { pinned });
        } else if (action === "archive") {
          patchRecord(spec.targetId, () => null);
          const back = leaveIfOpen(entry);
          await api.chatRecord.updateChat(spec.targetId, { archived: true });
          showUndoToast(t("chatRowArchived"), () => {
            api.chatRecord.updateChat(spec.targetId, { archived: false }).then(() => {
              refresh();
              back();
            }, failed);
          });
        }
      } catch {
        failed();
      }
      refresh();
    },
    [patchRecord, leaveIfOpen, refresh, failed, t],
  );

  const doDelete = useCallback(async () => {
    if (!confirm) return;
    const { entry, spec } = confirm;
    setConfirm(null);
    patchRecord(spec.targetId, () => null);
    const back = leaveIfOpen(entry);
    try {
      await api.chatRecord.deleteChat(spec.targetId);
      showUndoToast(t("chatRowDeleted"), () => {
        api.chatRecord.restoreChat(spec.targetId).then(() => {
          refresh();
          back();
        }, failed);
      });
    } catch {
      failed();
    }
    refresh();
  }, [confirm, patchRecord, leaveIfOpen, refresh, failed, t]);

  /** Clear the agent's main chat: the record hides everything before now,
   *  and the agent's own chat view (if open) re-reads its page, which then
   *  starts after the clear point. Nothing on the agent's side changes. */
  const doClear = useCallback(async () => {
    if (!clearing) return;
    const { entry, spec } = clearing;
    setClearing(null);
    const reread = () => {
      refresh();
      void qc.invalidateQueries({ queryKey: ["chat-history", entry.id] });
    };
    try {
      const res = await api.chatRecord.clearChat(spec.targetId);
      reread();
      showUndoToast(t("chatRowCleared"), () => {
        // The undo names its own clear: if another device cleared again in
        // the meantime (409 superseded) or already undid it (409
        // not_cleared), there is nothing left to undo — read the list again,
        // no error.
        api.chatRecord.unclearChat(spec.targetId, res.previousClearedAt ?? null, res.clearedAt ?? null).then(
          reread,
          (err) => {
            const gone = err instanceof Error && err.message.startsWith("API 409");
            if (gone) reread();
            else failed();
          },
        );
      });
    } catch (err) {
      const busy = err instanceof Error && err.message.startsWith("API 409") && err.message.includes('"busy"');
      if (!busy) return failed();
      useNotificationStore.getState().addNotification({
        type: "info",
        message: t("chatRowClearBusy", { name: spec.mainName ?? entry.title }),
        persistent: false,
      });
    }
  }, [clearing, qc, refresh, failed, t]);

  const doRename = useCallback(
    async (title: string) => {
      if (!rename) return;
      const { spec } = rename;
      setRename(null);
      try {
        if (spec.kind === "group") await api.groups.update(spec.targetId, { name: title });
        else {
          patchRecord(spec.targetId, (c) => ({ ...c, title }));
          await api.chatRecord.updateChat(spec.targetId, { title });
        }
      } catch {
        failed();
      }
      refresh();
    },
    [rename, patchRecord, refresh, failed],
  );

  // A further chat without its own title shows "<agent> · chat N"; its
  // record title is empty or the agent's name. Saving the bare agent name
  // would change nothing visible, so the field starts empty with the
  // visible label as a hint, and the bare agent name is refused.
  const renameUnnamed = rename?.spec.kind === "further" && !!rename.entry.ordinal;
  const dialogs = (
    <>
      <ConfirmDialog
        open={confirm !== null}
        kicker={t("chatRowDeleteKicker")}
        title={t("chatRowDeleteTitle")}
        body={t("chatRowDeleteBody")}
        confirmLabel={t("chatRowDelete")}
        cancelLabel={t("chatRowCancel")}
        // Both can be undone (toast), so neither is drawn as destructive.
        danger={false}
        onConfirm={() => void doDelete()}
        onCancel={() => setConfirm(null)}
      />
      <ConfirmDialog
        open={clearing !== null}
        kicker={t("chatRowClearKicker")}
        title={t("chatRowClearTitle", { name: clearing?.spec.mainName ?? clearing?.entry.title ?? "" })}
        body={t("chatRowClearBody")}
        confirmLabel={t("chatRowClearConfirm")}
        cancelLabel={t("chatRowCancel")}
        // Both can be undone (toast), so neither is drawn as destructive.
        danger={false}
        onConfirm={() => void doClear()}
        onCancel={() => setClearing(null)}
      />
      <RenameChatDialog
        open={rename !== null}
        value={renameUnnamed ? "" : (rename?.entry.title ?? "")}
        placeholder={renameUnnamed ? t("furtherChat", { name: rename.entry.title, n: rename.entry.ordinal! }) : undefined}
        validate={(v) =>
          v.trim().length > TITLE_MAX
            ? t("chatRowTooLong", { max: TITLE_MAX })
            : renameUnnamed && v.trim() === rename.entry.title
              ? t("chatRowSameAsAgent")
              : null
        }
        onSave={(v) => void doRename(v)}
        onClose={() => setRename(null)}
      />
    </>
  );
  return { run, dialogs };
}

/** `headerAction` (phone overview: the "+") stands at the right end of the
 *  first section label; with no chats at all it gets a "Chats" row of its own. */
export function ChatList({ onNavigate, headerAction = null }: { onNavigate?: () => void; headerAction?: ReactNode }) {
  const t = useTranslations("cockpit");
  const pathname = usePathname() ?? "/";
  const sections = useChatList();
  const { loaded } = sections;
  // The same query (and cache) as useChatList — read here for the facts the
  // pure list builder does not carry (pin, own title of the main chat).
  const { data: record } = useQuery({
    queryKey: RECORD_KEY,
    queryFn: () => api.chatRecord.listChats(),
    retry: false,
    refetchInterval: false,
  });
  const isAdmin = useIsAdmin();
  const facts = useMemo(
    () =>
      applyRecordFacts(sections, Array.isArray(record?.chats) ? record.chats : [], {
        canWriteRecord: isAdmin,
      }),
    [sections, record, isAdmin],
  );
  // A chat of the core that asks the operator something stands in "Needs you".
  const baseEntries = useMemo(
    () => [...facts.waiting, ...facts.pinned, ...facts.today, ...facts.earlier],
    [facts],
  );
  const asking = useLiveWaiting(baseEntries);
  const { waiting, pinned, today, earlier, menus } = useMemo(() => liftWaiting(facts, asking), [facts, asking]);
  const recent = useRecentChats();
  const openChat = useOpenChat();
  // The open chat is the one the sessions page remembered last (it writes
  // lib/recentChats on every pick and deep link) — or, while one is open,
  // the agent's further chat (its own row, not the agent's).
  const activeKey = activeChatKey(pathname, recent[0], openChat);
  const empty = loaded && waiting.length + pinned.length + today.length + earlier.length === 0;
  const { run, dialogs } = useRowActions(activeKey);
  const toastHost = useIsToastHost();
  // One question for all rows; the rows that did not change are not drawn again.
  const everyEntry = useMemo(() => [...waiting, ...pinned, ...today, ...earlier], [waiting, pinned, today, earlier]);
  const live = useLiveSteps(everyEntry);
  // The rows are drawn again only when their own facts change: the handler keeps one identity.
  const runRef = useRef(run);
  useEffect(() => {
    runRef.current = run;
  }, [run]);
  const onAction = useCallback<typeof run>((...args) => runRef.current(...args), []);
  const sectionProps = { activeKey, onNavigate, menus, onAction, live };
  // Today · Yesterday · Earlier, as the template groups (24.12.2026).
  const byDay = useMemo(() => splitYesterday(earlier), [earlier]);
  const groups = [
    { label: t("sectionWaiting"), entries: waiting, testId: "chat-section-waiting", count: true },
    { label: t("chatRowSectionPinned"), entries: pinned, testId: "chat-section-pinned" },
    { label: t("sectionToday"), entries: today, testId: "chat-section-today" },
    { label: t("sectionYesterday"), entries: byDay.yesterday, testId: "chat-section-yesterday" },
    { label: t("sectionEarlier"), entries: byDay.older, testId: "chat-section-earlier" },
  ];
  const first = groups.findIndex((g) => g.entries.length > 0);

  return (
    <div className="ui-scope flex flex-col min-h-0 font-sans" data-testid="chat-list">
      {headerAction && first === -1 && (
        <div className="flex items-center justify-between" data-testid="chat-list-head">
          <h3 className="px-2 pt-4 pb-1 text-xs font-medium text-ui-muted-foreground">
            {t("chatList")}
          </h3>
          {headerAction}
        </div>
      )}
      {groups.map((g, i) => (
        <Section key={g.testId} {...g} {...sectionProps} action={i === first ? headerAction : null} />
      ))}
      {empty && (
        <p className="px-2 pt-4 text-sm text-ui-muted-foreground">
          {t("emptyChats")}
        </p>
      )}
      {dialogs}
      {toastHost && <ChatUndoToast />}
    </div>
  );
}
