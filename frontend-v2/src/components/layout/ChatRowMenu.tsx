"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion, useReducedMotion } from "framer-motion";
import { useTranslations } from "next-intl";
import { IconArchive, IconChevronLeft, IconChevronRight, IconDeviceDesktop, IconEraser, IconFolder, IconPencil, IconPin, IconPinnedOff, IconTrash, IconX, type Icon } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { OVERLAY_SHEET, OVERLAY_WINDOW } from "@/components/foundation/Overlay";
import { cn } from "@/lib/utils";

/**
 * The row actions of the chat list (operator 28.11.2026: "I can't delete
 * chats, that should be possible in the list on the left").
 *
 * Desktop: a "…" button on hover / focus of a row opens a small menu next to
 * it. Phone: a long press on a row (or the "…" the open row always shows)
 * opens the same actions as a bottom sheet. Delete is last; it asks once,
 * then an undo toast offers the chat back for a few seconds (the backend
 * keeps it restorable much longer), so it is not drawn as destructive.
 *
 * Look: the foundation overlay's sheet and window (operator 2026-12-25). The
 * shell stays its own: the finger that long-pressed a row lifts over the
 * scrim, and only a press that started on the scrim may close it.
 *
 * An agent's main chat cannot be deleted; it offers "Clear history" in that
 * place instead (operator 28.11.2026: the chat stays in the list, empty).
 * Same pattern: ask once, then an undo toast.
 */

/** What a row stands for, as far as its actions go. */
export type RowMenuKind =
  /** A further chat of an agent (chat record, S2) — every action. */
  | "further"
  /** The agent row = the agent's own default chat: it cannot be archived or
   *  deleted (the importer routes every session nobody pinned into it), and
   *  it is not renamed — the row always shows the agent's name. Its history
   *  can be cleared instead. */
  | "main"
  /** A group room: rename and archive (groups have no pin and no delete). */
  | "group";

export type RowAction = "rename" | "pin" | "unpin" | "archive" | "delete" | "clear";

/** The actions a row of `kind` offers, in menu order — the destructive one
 *  (Delete, or Clear history on a main chat) always last. */
export function rowMenuItems(kind: RowMenuKind, pinned: boolean): RowAction[] {
  const pin: RowAction = pinned ? "unpin" : "pin";
  if (kind === "main") return [pin, "clear"];
  if (kind === "group") return ["rename", "archive"];
  return ["rename", pin, "archive", "delete"];
}

const ICONS: Record<RowAction, Icon> = {
  rename: IconPencil,
  pin: IconPin,
  unpin: IconPinnedOff,
  archive: IconArchive,
  delete: IconTrash,
  clear: IconEraser,
};

const LABEL_KEYS: Record<RowAction, string> = {
  rename: "chatRowRename",
  pin: "chatRowPin",
  unpin: "chatRowUnpin",
  archive: "chatRowArchive",
  delete: "chatRowDelete",
  clear: "chatRowClear",
};

/** Phone layout: the menu comes up as a sheet (the overview is phone-only). */
export function prefersSheet(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") return false;
  return window.matchMedia("(max-width: 767px)").matches;
}

const MENU_WIDTH = 224;
/** A page in the same window is wider than the plain menu: names, sizes and times fit. */
const PAGE_WIDTH = 340;

/** An extra entry of the open chat's menu (ADR-121): Files and Computer. */
export interface RowExtra {
  id: "files" | "computer";
  text: string;
  /** Right-hand detail: the file count (null while it is read) or the state word. */
  detail?: string | null;
}

/** A page that replaces the entries in the same window/sheet (Files, Computer). */
export interface RowPage {
  title: string;
  content: ReactNode;
}

export function ChatRowMenu({
  open,
  anchor,
  sheet,
  title,
  kind,
  pinned,
  actions,
  extras,
  page,
  onAction,
  onExtra,
  onBack,
  onClose,
}: {
  open: boolean;
  /** The "…" button (desktop menu position; focus goes back to it). */
  anchor: HTMLElement | null;
  sheet: boolean;
  /** The row's title — the sheet's heading and the menu's name. */
  title: string;
  kind: RowMenuKind;
  pinned: boolean;
  /** Overrides the row's own actions (a viewer without admin rights gets none). */
  actions?: RowAction[];
  extras?: RowExtra[];
  page?: RowPage | null;
  onAction: (action: RowAction) => void;
  onExtra?: (id: RowExtra["id"]) => void;
  onBack?: () => void;
  onClose: () => void;
}) {
  const t = useTranslations("cockpit");
  const reduce = useReducedMotion();
  const menuRef = useRef<HTMLDivElement>(null);
  const scrimPressed = useRef(false);
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const all = actions ?? rowMenuItems(kind, pinned);
  const extrasList = extras ?? [];
  const cut = all.findIndex((a) => a === "archive" || a === "delete" || a === "clear");
  const before = cut < 0 ? all : all.slice(0, cut);
  const after = cut < 0 ? [] : all.slice(cut);
  const onPage = !!page;

  useLayoutEffect(() => {
    if (!open || sheet || !anchor) return;
    const r = anchor.getBoundingClientRect();
    const width = onPage ? Math.min(PAGE_WIDTH, window.innerWidth - 16) : MENU_WIDTH;
    const left = Math.min(Math.max(8, r.left), Math.max(8, window.innerWidth - width - 8));
    const estimated = onPage ? 420 : (all.length + extrasList.length) * 40 + 16;
    const below = r.bottom + 4;
    const top = below + estimated > window.innerHeight - 8 ? Math.max(8, r.top - estimated - 4) : below;
    setPos({ top, left });
  }, [open, sheet, anchor, onPage, all.length, extrasList.length]);

  // First item takes focus; a page takes it on its back button and hands it
  // back to the entry it came from. Esc / Tab / a click outside close and hand
  // focus back to the "…" button.
  const wasPage = useRef(false);
  const lastExtra = useRef<RowExtra["id"] | null>(null);
  const closeRef = useRef(onClose);
  const backRef = useRef(onBack);
  closeRef.current = onClose;
  backRef.current = onBack;
  useEffect(() => {
    if (!open) {
      wasPage.current = false;
      return;
    }
    const id = requestAnimationFrame(() => {
      if (onPage) {
        wasPage.current = true;
        menuRef.current?.querySelector<HTMLElement>('[data-testid="chat-row-page-back"]')?.focus();
      } else if (wasPage.current) {
        wasPage.current = false;
        menuRef.current?.querySelector<HTMLElement>(`[data-extra="${lastExtra.current ?? "files"}"]`)?.focus();
      } else {
        menuRef.current?.querySelector<HTMLElement>('[role="menuitem"]')?.focus();
      }
    });
    const outsideOverlay = (node: Node | null): boolean => {
      const el = node instanceof Element ? node : node?.parentElement;
      if (!el || menuRef.current?.contains(el)) return false;
      return !!el.closest('[data-overlay-panel], [data-testid="overlay-backdrop"]');
    };
    const onPointer = (e: PointerEvent) => {
      const target = e.target as Node;
      if (menuRef.current?.contains(target) || anchor?.contains(target)) return;
      // A window opened above this menu (a picture of the Files page) keeps
      // its own presses and Esc keys; only its own close closes it.
      if (outsideOverlay(target)) return;
      closeRef.current();
    };
    // Esc closes wherever focus is (before the first item took it, too) —
    // caught first so nothing around the list closes on the same Escape. On
    // a page it only goes back to the entries.
    const onEsc = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      if (outsideOverlay(document.activeElement)) return;
      e.preventDefault();
      e.stopPropagation();
      if (onPage) {
        backRef.current?.();
        return;
      }
      closeRef.current();
      anchor?.focus();
    };
    const onResize = () => closeRef.current();
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onEsc, true);
    if (!sheet) window.addEventListener("resize", onResize);
    return () => {
      cancelAnimationFrame(id);
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onEsc, true);
      window.removeEventListener("resize", onResize);
    };
  }, [open, sheet, anchor, onPage]);

  const close = useCallback(() => {
    onClose();
    anchor?.focus();
  }, [onClose, anchor]);

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (page) return;
    const list = Array.from(menuRef.current?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
    const at = list.indexOf(document.activeElement as HTMLElement);
    let next: number | null = null;
    if (e.key === "ArrowDown") next = at < 0 ? 0 : (at + 1) % list.length;
    else if (e.key === "ArrowUp") next = at <= 0 ? list.length - 1 : at - 1;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = list.length - 1;
    else if (e.key === "Tab") {
      // A Tab trap around the list must not pull focus out of a closing menu.
      e.preventDefault();
      e.stopPropagation();
      close();
      return;
    }
    if (next !== null) {
      e.preventDefault();
      list[next]?.focus();
    }
  };

  if (typeof document === "undefined") return null;

  const actionButton = (action: RowAction) => {
    const Glyph = ICONS[action];
    return (
      <button
        key={action}
        type="button"
        role="menuitem"
        data-action={action}
        onClick={() => {
          onClose();
          onAction(action);
        }}
        className={cn(
          "flex w-full items-center gap-3 rounded-lg px-3 text-left text-ui-foreground outline-none transition-colors hover:bg-ui-muted focus-visible:bg-ui-muted",
          sheet ? "min-h-12 text-base" : "min-h-9 rounded-md text-sm",
        )}
      >
        <Glyph size={sheet ? 20 : 16} stroke={1.75} aria-hidden className="shrink-0 text-ui-muted-foreground" />
        <span className="truncate">{t(LABEL_KEYS[action])}</span>
      </button>
    );
  };

  const extraButton = (extra: RowExtra) => {
    const Glyph = extra.id === "files" ? IconFolder : IconDeviceDesktop;
    return (
      <button
        key={extra.id}
        type="button"
        role="menuitem"
        data-extra={extra.id}
        onClick={() => {
          lastExtra.current = extra.id;
          onExtra?.(extra.id);
        }}
        className={cn(
          "flex w-full items-center gap-3 rounded-lg px-3 text-left text-ui-foreground outline-none transition-colors hover:bg-ui-muted focus-visible:bg-ui-muted",
          sheet ? "min-h-12 text-base" : "min-h-9 rounded-md text-sm",
        )}
      >
        <Glyph size={sheet ? 20 : 16} stroke={1.75} aria-hidden className="shrink-0 text-ui-muted-foreground" />
        <span className="min-w-0 flex-1 truncate">{extra.text}</span>
        <span className="min-w-6 shrink-0 text-right text-xs tabular-nums text-ui-muted-foreground" aria-hidden={!extra.detail}>
          {extra.detail ?? ""}
        </span>
        <IconChevronRight size={sheet ? 18 : 14} stroke={1.75} aria-hidden className="shrink-0 text-ui-muted-foreground" />
      </button>
    );
  };

  const body = page ? (
    <div
      ref={menuRef}
      role="dialog"
      aria-label={page.title}
      className={cn("flex flex-col gap-3", sheet ? "min-h-0 flex-1 overflow-y-auto px-2 pb-2" : "p-2")}
    >
      <div className="flex items-center gap-1">
        <Button variant="ghost" size="icon" aria-label={t("chatRowBack")} data-testid="chat-row-page-back" onClick={() => onBack?.()} className="shrink-0">
          <IconChevronLeft aria-hidden stroke={1.75} />
        </Button>
        <h2 className="min-w-0 flex-1 truncate text-base font-semibold tracking-tight">{page.title}</h2>
      </div>
      {page.content}
    </div>
  ) : (
    <div ref={menuRef} role="menu" aria-label={t("chatRowMenu", { name: title })} onKeyDown={onKeyDown} className={cn("flex flex-col", sheet ? "px-2 pb-2" : "p-1")}>
      {before.map(actionButton)}
      {extrasList.length > 0 ? (
        <>
          {before.length > 0 ? <div aria-hidden className="my-1 hairline-b" /> : null}
          {extrasList.map(extraButton)}
          {after.length > 0 ? <div aria-hidden className="my-1 hairline-b" /> : null}
        </>
      ) : null}
      {after.map(actionButton)}
    </div>
  );

  const ease = [0.16, 1, 0.3, 1] as const;
  return createPortal(
    <AnimatePresence>
      {open &&
        (sheet ? (
          <div key="sheet" className="ui-scope fixed inset-0 z-[100] flex items-end" data-testid="chat-row-sheet">
            <motion.button
              type="button"
              // The close button in the head is the one screen readers get.
              aria-hidden
              tabIndex={-1}
              data-testid="chat-row-scrim"
              // The finger that long-pressed the row lifts over this scrim
              // and the browser sends it a click: close only on a press that
              // started here.
              onPointerDown={() => {
                scrimPressed.current = true;
              }}
              onClick={() => {
                if (scrimPressed.current) close();
                scrimPressed.current = false;
              }}
              className="absolute inset-0 cursor-pointer bg-ui-scrim"
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              transition={{ duration: reduce ? 0 : 0.2 }}
            />
            <motion.div
              className={cn(OVERLAY_SHEET, "relative w-full px-safe pb-safe", onPage && "flex max-h-[85dvh] flex-col overflow-hidden")}
              initial={{ y: "100%" }}
              animate={{ y: 0 }}
              exit={{ y: "100%", transition: { duration: reduce ? 0 : 0.2, ease: [0.32, 0, 0.67, 0] } }}
              transition={{ duration: reduce ? 0 : 0.3, ease }}
            >
              <div aria-hidden className="mx-auto mt-2 mb-1 h-1 w-9 shrink-0 rounded-full bg-ui-muted-foreground/35" />
              {page ? null : (
                <div className="flex h-12 shrink-0 items-center pr-1 pl-5">
                  <p className="min-w-0 flex-1 truncate text-base font-semibold tracking-tight">{title}</p>
                  <Button variant="ghost" size="icon" aria-label={t("chatRowClose")} onClick={close}>
                    <IconX stroke={1.75} />
                  </Button>
                </div>
              )}
              {body}
            </motion.div>
          </div>
        ) : (
          pos && (
            <motion.div
              key="menu"
              data-testid="chat-row-menu"
              className={cn(OVERLAY_WINDOW, "fixed z-[100]", onPage && "max-h-[calc(100dvh-16px)] overflow-y-auto")}
              style={{
                top: pos.top,
                left: pos.left,
                width: onPage ? Math.min(PAGE_WIDTH, Math.max(240, window.innerWidth - 16)) : MENU_WIDTH,
              }}
              initial={{ opacity: 0, y: -4, scale: 0.98 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={{ opacity: 0, scale: 0.98, transition: { duration: reduce ? 0 : 0.12 } }}
              transition={{ duration: reduce ? 0 : 0.18, ease }}
            >
              {body}
            </motion.div>
          )
        ))}
    </AnimatePresence>,
    document.body,
  );
}

// ── Long press (phone) ──────────────────────────────────────────────────────

export const LONG_PRESS_MS = 500;
const MOVE_TOLERANCE_PX = 10;

/**
 * Long press on a touch row: opens the menu after {@link LONG_PRESS_MS},
 * cancelled by a move (scrolling the list) or an early lift. The click the
 * lift produces afterwards is swallowed, so the row does not also open.
 * Mouse and pen keep their normal click (desktop has the "…" button).
 */
export function useLongPress(onLongPress: () => void) {
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const start = useRef<{ x: number; y: number } | null>(null);
  const fired = useRef(false);
  /** The last press was a finger (a right click keeps the browser menu). */
  const touch = useRef(false);

  const cancel = useCallback(() => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    start.current = null;
  }, []);

  useEffect(() => cancel, [cancel]);

  return {
    onPointerDown: (e: React.PointerEvent) => {
      fired.current = false;
      touch.current = e.pointerType === "touch";
      if (e.pointerType !== "touch") return;
      start.current = { x: e.clientX, y: e.clientY };
      timer.current = setTimeout(() => {
        fired.current = true;
        timer.current = null;
        onLongPress();
      }, LONG_PRESS_MS);
    },
    onPointerMove: (e: React.PointerEvent) => {
      if (!start.current) return;
      if (Math.abs(e.clientX - start.current.x) > MOVE_TOLERANCE_PX || Math.abs(e.clientY - start.current.y) > MOVE_TOLERANCE_PX) {
        cancel();
      }
    },
    onPointerUp: cancel,
    onPointerCancel: cancel,
    onClickCapture: (e: React.MouseEvent) => {
      if (fired.current) {
        e.preventDefault();
        e.stopPropagation();
        fired.current = false;
      }
    },
    // Android (and Chrome's touch mode) fires a context menu on a long
    // press — often with a pointercancel just before it, which stops the
    // timer. The row's own menu replaces the browser's; iOS shows no
    // context menu (the CSS callout is off) and relies on the timer.
    onContextMenu: (e: React.MouseEvent) => {
      if (!touch.current) return;
      e.preventDefault();
      if (!fired.current) {
        cancel();
        fired.current = true;
        onLongPress();
      }
    },
  };
}

// ── Undo toast ──────────────────────────────────────────────────────────────

/** How long the undo stays offered (the backend keeps the chat 30 days). */
export const UNDO_MS = 8000;

type UndoToast = { id: number; message: string; undo: () => void };

let current: UndoToast | null = null;
let seq = 0;
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((l) => l());

/** Shows the undo toast (one at a time — a newer one replaces it). */
export function showUndoToast(message: string, undo: () => void): void {
  current = { id: ++seq, message, undo };
  emit();
}

export function dismissUndoToast(id?: number): void {
  if (!current || (id !== undefined && current.id !== id)) return;
  current = null;
  emit();
}

function useUndoToastState(): UndoToast | null {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => current,
    () => null,
  );
}

/**
 * The chat list sits twice in the shell (desktop column, phone overview); the
 * overview unmounts on leave. The toast is drawn by the first list mounted —
 * the column, which stays mounted (CSS-hidden on the phone) — so leaving the
 * overview never takes an open undo with it.
 */
const hosts: symbol[] = [];

export function useIsToastHost(): boolean {
  const [me] = useState(() => Symbol("chat-list"));
  const [host, setHost] = useState(false);
  useEffect(() => {
    hosts.push(me);
    const sync = () => setHost(hosts[0] === me);
    sync();
    listeners.add(sync);
    return () => {
      hosts.splice(hosts.indexOf(me), 1);
      listeners.delete(sync);
      emit();
    };
  }, [me]);
  return host;
}

export function ChatUndoToast() {
  const t = useTranslations("cockpit");
  const toast = useUndoToastState();
  const reduce = useReducedMotion();

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => dismissUndoToast(toast.id), UNDO_MS);
    return () => clearTimeout(timer);
  }, [toast]);

  if (typeof document === "undefined") return null;
  return createPortal(
    <div role="status" aria-live="polite" className="fixed inset-x-0 bottom-4 z-[110] flex justify-center px-4 pointer-events-none pb-safe-bottom">
      <AnimatePresence>
        {toast && (
          <motion.div
            key={toast.id}
            data-testid="chat-undo-toast"
            className={cn(OVERLAY_WINDOW, "pointer-events-auto flex min-h-12 w-full max-w-sm items-center gap-3 pr-2 pl-4")}
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: 8, transition: { duration: 0.12 } }}
            transition={{ duration: reduce ? 0 : 0.18 }}
          >
            <span className="min-w-0 flex-1 truncate text-sm text-ui-foreground">
              {toast.message}
            </span>
            <button
              type="button"
              data-testid="chat-undo"
              onClick={() => {
                dismissUndoToast(toast.id);
                toast.undo();
              }}
              className="min-h-10 shrink-0 rounded-md px-3 text-sm font-semibold text-ui-foreground transition-colors hover:bg-ui-muted"
            >
              {t("chatRowUndo")}
            </button>
          </motion.div>
        )}
      </AnimatePresence>
    </div>,
    document.body,
  );
}
