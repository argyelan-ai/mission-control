"use client";

/** A small preview of an attached picture; the plain tile where there is none. */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Dialog } from "@base-ui/react/dialog";
import { useTranslations } from "next-intl";
import { IconChevronLeft, IconChevronRight, IconFile, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { useAuthBlob } from "@/hooks/useAuthBlob";
import { attachmentUrl } from "@/lib/chatCore/transport";
import type { SentAttachment } from "@/lib/chatCore/types";

/** Kinds a browser draws as a picture and nothing else (an SVG can carry code). */
const DRAWN = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
export const isPicture = (mime: string | null | undefined): boolean => DRAWN.has(mime ?? "");

/** Files that were attached on this page: shown without asking the server, which
 *  gives a file only once a message of the chat names it. */
const own = new Map<string, File>();
export const remember = (id: string, file: File) => void own.set(id, file);

/** The chat whose files are shown. */
export const ChatId = createContext("");

export interface PictureItem {
  id: string;
  name: string;
  src: string;
}

interface GalleryValue {
  register: (item: PictureItem) => void;
  unregister: (id: string) => void;
  items: PictureItem[];
}

const Gallery = createContext<GalleryValue | null>(null);

/** The pictures of one message, in the order they were attached. */
const shownPicture = (attachment: SentAttachment): boolean => isPicture(attachment.mime ?? own.get(attachment.id)?.type);

export function PictureGroup({ attachments, children }: { attachments: SentAttachment[]; children: ReactNode }) {
  const order = useMemo(() => attachments.filter(shownPicture).map((a) => a.id), [attachments]);
  const [shown, setShown] = useState<Map<string, PictureItem>>(() => new Map());
  const register = useCallback((item: PictureItem) => {
    setShown((now) => {
      const old = now.get(item.id);
      if (old && old.name === item.name && old.src === item.src) return now;
      const next = new Map(now);
      next.set(item.id, item);
      return next;
    });
  }, []);
  const unregister = useCallback((id: string) => {
    setShown((now) => {
      if (!now.has(id)) return now;
      const next = new Map(now);
      next.delete(id);
      return next;
    });
  }, []);
  const items = useMemo(
    () => order.map((id) => shown.get(id)).filter((item): item is PictureItem => !!item),
    [order, shown],
  );
  const value = useMemo(() => ({ register, unregister, items }), [register, unregister, items]);
  return <Gallery.Provider value={value}>{children}</Gallery.Provider>;
}

const TILE = "size-16 shrink-0 rounded-md bg-ui-muted object-cover";
const SWIPE_PX = 48;

let markerSeq = 0;

const NameTile = ({ name }: { name: string }) => (
  <span className="flex max-w-full items-center gap-1.5 rounded-md bg-ui-card px-2 py-1 text-xs">
    <IconFile aria-hidden className="size-3.5 shrink-0" stroke={1.75} />
    <span className="truncate">{name}</span>
  </span>
);

/** A file still on this device. */
export function LocalPicture({ file, name, className = "size-8 shrink-0 rounded-sm object-cover" }: { file: File; name?: string; className?: string }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    const next = URL.createObjectURL(file);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [file]);
  // eslint-disable-next-line @next/next/no-img-element
  return url ? <img src={url} alt={name ?? ""} title={name} className={className} /> : <span className={className} />;
}

function PictureViewer({
  items,
  startId,
  onClose,
  returnFocus,
}: {
  items: PictureItem[];
  startId: string;
  onClose: () => void;
  returnFocus: React.RefObject<HTMLButtonElement | null>;
}) {
  const t = useTranslations("conversation.picture");
  const [currentId, setCurrentId] = useState(startId);
  const index = Math.max(0, items.findIndex((item) => item.id === currentId));
  const item = items[index] ?? items[0];
  const count = items.length;
  const hasMany = count > 1;
  const go = useCallback(
    (step: 1 | -1) => {
      const next = items[index + step];
      if (next) setCurrentId(next.id);
    },
    [items, index],
  );
  const closeRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);
  const swipe = useRef<{ id: number; x: number; y: number } | null>(null);

  useEffect(() => void (onCloseRef.current = onClose), [onClose]);

  // One history entry while it is open, so that a phone's back gesture closes it.
  // Written a moment later: an effect that is undone at once leaves nothing behind.
  useEffect(() => {
    const marker = `picture-${++markerSeq}`;
    const mine = () => (window.history.state as { __mcPicture?: string } | null)?.__mcPicture === marker;
    let pushed = false;
    const timer = window.setTimeout(() => {
      window.history.pushState({ ...(window.history.state ?? {}), __mcPicture: marker }, "", window.location.href);
      pushed = true;
    }, 0);
    const onPop = () => {
      if (pushed && !mine()) onCloseRef.current();
    };
    window.addEventListener("popstate", onPop);
    return () => {
      window.clearTimeout(timer);
      window.removeEventListener("popstate", onPop);
      // Only its own entry is taken back, never a page opened in the meantime.
      if (pushed && mine()) window.history.back();
    };
  }, []);

  useEffect(() => {
    if (!hasMany) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
      e.preventDefault();
      go(e.key === "ArrowRight" ? 1 : -1);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [go, hasMany]);

  const save = () => {
    if (!item) return;
    const a = document.createElement("a");
    a.href = item.src;
    a.download = item.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  };

  if (!item) return null;

  return (
    <Dialog.Root open onOpenChange={(next) => (next ? undefined : onCloseRef.current())}>
      <Dialog.Portal>
        <Dialog.Popup
          initialFocus={closeRef}
          finalFocus={returnFocus}
          aria-label={item.name}
          data-testid="picture-viewer"
          className="ui-scope ui-focus-none fixed inset-0 z-200 flex flex-col bg-ui-background px-safe pt-safe pb-safe"
          onClick={(e) => {
            if (e.target === e.currentTarget) onCloseRef.current();
          }}
        >
          <div className="flex shrink-0 items-center gap-2 p-2">
            <span className="min-w-0 flex-1 truncate text-sm font-medium text-ui-foreground">{item.name}</span>
            {hasMany ? (
              <span className="shrink-0 text-sm tabular-nums text-ui-muted-foreground" aria-live="polite">
                {t("position", { n: index + 1, count })}
              </span>
            ) : null}
            <Button variant="secondary" onClick={save} className="touch:min-w-11">
              {t("save")}
            </Button>
            <button
              ref={closeRef}
              type="button"
              aria-label={t("close")}
              onClick={() => onCloseRef.current()}
              className="inline-flex size-8 shrink-0 items-center justify-center rounded-md bg-ui-secondary text-ui-foreground hover:bg-ui-muted touch:min-h-11 touch:min-w-11"
            >
              <IconX aria-hidden className="size-4" stroke={1.75} />
            </button>
          </div>
          <div
            data-testid="picture-stage"
            className="relative flex min-h-0 flex-1 touch-pan-y touch-pinch-zoom select-none items-center justify-center overflow-hidden p-4"
            onClick={(e) => {
              if (e.target === e.currentTarget) onCloseRef.current();
            }}
            onPointerDown={(e) => {
              // No capture: it would turn a tap on an arrow into a tap beside the picture.
              if (!hasMany || e.pointerType === "mouse") return;
              swipe.current = { id: e.pointerId, x: e.clientX, y: e.clientY };
            }}
            onPointerUp={(e) => {
              const start = swipe.current;
              if (!start || start.id !== e.pointerId) return;
              swipe.current = null;
              const dx = e.clientX - start.x;
              const dy = e.clientY - start.y;
              if (Math.abs(dx) >= SWIPE_PX && Math.abs(dx) > Math.abs(dy)) go(dx < 0 ? 1 : -1);
            }}
            onPointerCancel={() => void (swipe.current = null)}
          >
            {hasMany ? (
              <>
                <Button
                  variant="secondary"
                  size="icon"
                  disabled={index <= 0}
                  aria-label={t("previous")}
                  onClick={() => go(-1)}
                  className="absolute left-2 top-1/2 -translate-y-1/2"
                >
                  <IconChevronLeft aria-hidden />
                </Button>
                <Button
                  variant="secondary"
                  size="icon"
                  disabled={index >= count - 1}
                  aria-label={t("next")}
                  onClick={() => go(1)}
                  className="absolute right-2 top-1/2 -translate-y-1/2"
                >
                  <IconChevronRight aria-hidden />
                </Button>
              </>
            ) : null}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={item.src}
              alt={item.name}
              draggable={false}
              className="h-auto max-h-full w-auto max-w-full object-contain"
              onClick={(e) => e.stopPropagation()}
            />
          </div>
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export function SentFile({ file }: { file: SentAttachment }) {
  const t = useTranslations("conversation.picture");
  const chatId = useContext(ChatId);
  const gallery = useContext(Gallery);
  const mine = own.get(file.id);
  const picture = shownPicture(file);
  const { blobUrl, error } = useAuthBlob(picture && chatId && !mine ? attachmentUrl(chatId, file.id) : null, file.mime ?? mine?.type);
  const [localUrl, setLocalUrl] = useState<string | null>(null);
  // Which address the browser could not draw (not a yes/no reset by an effect:
  // the browser may report it before that effect has run).
  const [brokenSrc, setBrokenSrc] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const tileRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    if (!picture || !mine) {
      setLocalUrl(null);
      return;
    }
    const next = URL.createObjectURL(mine);
    setLocalUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [picture, mine]);

  const src = mine ? localUrl : blobUrl;
  const broken = src !== null && brokenSrc === src;

  const register = gallery?.register;
  const unregister = gallery?.unregister;
  useEffect(() => {
    if (!register || !unregister || !picture || !src || error || broken) return;
    register({ id: file.id, name: file.name, src });
    return () => unregister(file.id);
  }, [register, unregister, picture, src, error, broken, file.id, file.name]);

  const self = useMemo<PictureItem | null>(
    () => (picture && src && !error && !broken ? { id: file.id, name: file.name, src } : null),
    [picture, src, error, broken, file.id, file.name],
  );
  const listed = gallery?.items;
  const items = useMemo(() => {
    const shown = listed ?? [];
    if (!self) return shown;
    return shown.some((item) => item.id === self.id) ? shown : [...shown, self];
  }, [listed, self]);

  if (!picture || error || broken) return <NameTile name={file.name} />;
  if (!src) return <span className={TILE} role="img" aria-label={file.name} />;

  return (
    <>
      <button
        ref={tileRef}
        type="button"
        aria-label={t("open", { name: file.name })}
        onClick={() => setOpen(true)}
        className="block size-16 shrink-0 rounded-md touch:min-h-11 touch:min-w-11"
      >
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={src} alt={file.name} title={file.name} className={TILE} onError={() => setBrokenSrc(src)} />
      </button>
      {open ? <PictureViewer items={items} startId={file.id} onClose={() => setOpen(false)} returnFocus={tileRef} /> : null}
    </>
  );
}
