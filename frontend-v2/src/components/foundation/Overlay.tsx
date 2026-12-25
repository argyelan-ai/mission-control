"use client";

/**
 * Dialog and Popover of Style A. One API each, two shapes: on a phone both are
 * a sheet from the bottom (swipe down, tap outside or Esc closes it), on the
 * desktop a centred dialog or a panel anchored to its trigger.
 *
 * All of them render into document.body (DESIGN.md, Portal rule) and therefore
 * carry `ui-scope` themselves — outside the scope the tokens do not exist.
 * Focus moves in on opening, is held by dialog and sheet, and returns to the
 * trigger on closing (Base UI).
 */

import { useSyncExternalStore, type ReactElement, type ReactNode, type RefObject } from "react";
import { useTranslations } from "next-intl";
import { Dialog as DialogPrimitive } from "@base-ui/react/dialog";
import { Drawer as DrawerPrimitive } from "@base-ui/react/drawer";
import { Popover as PopoverPrimitive } from "@base-ui/react/popover";
import { IconX } from "@tabler/icons-react";
import { cn } from "@/lib/utils";
import { Button } from "./Button";

const PHONE = "(max-width: 767px)";

// Older WebKit (and some test doubles) only know addListener/removeListener.
function subscribePhone(fn: () => void) {
  const query = window.matchMedia?.(PHONE);
  if (query?.addEventListener) query.addEventListener("change", fn);
  else query?.addListener?.(fn);
  return () => {
    if (query?.removeEventListener) query.removeEventListener("change", fn);
    else query?.removeListener?.(fn);
  };
}

export function usePhone(): boolean {
  return useSyncExternalStore(subscribePhone, () => !!window.matchMedia?.(PHONE).matches, () => false);
}

export interface OverlayProps {
  /** Always announced; `hideTitle` when the content carries its own heading. */
  title: string;
  hideTitle?: boolean;
  /** The id of the content's own heading, which then names the window. */
  labelledBy?: string;
  /** The content brings its own heading and spacing; the overlay gives only the
   *  shell, named by `labelledBy` or else by `title` (as aria-label). */
  bare?: boolean;
  /** Dialog and sheet: false keeps it open on a click outside (a form); Esc still closes. */
  dismissible?: boolean;
  /** The element that opens it. Leave out and drive `open` instead. */
  trigger?: ReactElement;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  className?: string;
  /** Dialog and sheet: what gets the focus on opening (a field). By default a
   *  field that focused itself keeps it, then a `bare` window's first field,
   *  else the first button or the panel. */
  initialFocus?: RefObject<HTMLElement | null>;
  children: ReactNode;
}

// Calm in and out (style "Lebendig"): only opacity and transform; the scope
// stops all of it under prefers-reduced-motion (ui-foundation.css).
const FADE = "transition-opacity duration-200 data-starting-style:opacity-0 data-ending-style:opacity-0";
const POP = "transition-[opacity,scale,translate] duration-200 ease-(--ui-ease-out) data-starting-style:translate-y-2 data-starting-style:scale-[0.98] data-starting-style:opacity-0 data-ending-style:scale-[0.98] data-ending-style:opacity-0 data-ending-style:duration-150";
const PANEL = "ui-scope ui-focus-none hairline bg-ui-popover";
/** The look of a sheet and of a desktop window or menu, for a shell that cannot use the parts below. */
export const OVERLAY_SHEET = cn(PANEL, "ui-lift-sheet rounded-t-2xl border-x-0 border-b-0");
export const OVERLAY_WINDOW = cn(PANEL, "ui-lift-dialog rounded-xl");

// A field that focused itself on mounting (autoFocus) keeps the focus. A bare
// window (older content that focused its field in an effect, before the panel
// was there) gives it to its first field, with a mouse and keyboard only. Otherwise the default: the first
// tabbable element or the panel.
const FIELD = "input:not([disabled]):not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea:not([disabled]), select:not([disabled])";
function startFocus(bare?: boolean) {
  return (): boolean | HTMLElement => {
    if (document.activeElement?.closest("[data-overlay-panel]")) return false;
    // Never on a finger device: a focused field would raise the keyboard
    // over a sheet the person only opened to look or pick.
    if (!bare || window.matchMedia?.("(pointer: coarse)").matches) return true;
    const panels = document.querySelectorAll<HTMLElement>("[data-overlay-panel]");
    return panels[panels.length - 1]?.querySelector<HTMLElement>(FIELD) ?? true;
  };
}
/** How a window is named: its title row, its own heading, or its title as a label. */
function naming(title: string, labelledBy?: string, bare?: boolean) {
  if (labelledBy) return { "aria-labelledby": labelledBy };
  return bare ? { "aria-label": title } : {};
}

// On a phone the viewport carries `keyboard-frame` (globals.css): it then
// covers only the part above the keyboard, and the panel inside is bounded by
// it (`max-h-full`, `100%`) instead of the full window height.
function Sheet({ title, hideTitle, labelledBy, bare, dismissible = true, trigger, open, onOpenChange, className, initialFocus, children }: OverlayProps) {
  const t = useTranslations("common");
  const head = !hideTitle && !labelledBy && !bare;
  return (
    <DrawerPrimitive.Root open={open} onOpenChange={(next) => onOpenChange?.(next)} disablePointerDismissal={!dismissible}>
      {trigger ? <DrawerPrimitive.Trigger render={trigger} /> : null}
      <DrawerPrimitive.Portal>
        <DrawerPrimitive.Backdrop data-testid="overlay-backdrop" className={cn("ui-scope fixed inset-0 z-100 bg-ui-scrim", FADE)} />
        <DrawerPrimitive.Viewport className="ui-scope keyboard-frame fixed inset-0 z-100 flex items-end">
          <DrawerPrimitive.Popup
            data-overlay-panel=""
            initialFocus={initialFocus ?? startFocus(bare)}
            {...naming(title, labelledBy, bare)}
            className={cn(
              OVERLAY_SHEET,
              "flex max-h-[calc(100%_-_max(52px,var(--sheet-top-gap)))] w-full translate-y-(--drawer-swipe-movement-y) flex-col px-safe pb-safe",
              "transition-transform duration-300 ease-[cubic-bezier(0.32,0.72,0,1)] data-starting-style:translate-y-full data-ending-style:translate-y-full data-swiping:duration-0 data-swiping:select-none",
            )}
          >
            <div aria-hidden className="mx-auto mt-2 mb-1 h-1 w-9 shrink-0 rounded-full bg-ui-muted-foreground/35" />
            {labelledBy || bare ? null : (
              <div className={head ? "flex h-12 shrink-0 items-center pr-1 pl-5" : "sr-only"}>
                <DrawerPrimitive.Title className="min-w-0 flex-1 truncate text-base font-semibold tracking-tight">{title}</DrawerPrimitive.Title>
                {head ? <DrawerPrimitive.Close render={<Button variant="ghost" size="icon" aria-label={t("close")} />}><IconX stroke={1.75} /></DrawerPrimitive.Close> : null}
              </div>
            )}
            <DrawerPrimitive.Content className={cn("flex min-h-0 flex-col overflow-y-auto overscroll-contain", !bare && "px-5 pt-1 pb-3", className)}>{children}</DrawerPrimitive.Content>
          </DrawerPrimitive.Popup>
        </DrawerPrimitive.Viewport>
      </DrawerPrimitive.Portal>
    </DrawerPrimitive.Root>
  );
}

export function Dialog(props: OverlayProps) {
  const t = useTranslations("common");
  const phone = usePhone();
  if (phone) return <Sheet {...props} />;
  const { title, hideTitle, labelledBy, bare, dismissible = true, trigger, open, onOpenChange, className, initialFocus, children } = props;
  const head = !hideTitle && !labelledBy && !bare;
  return (
    <DialogPrimitive.Root open={open} onOpenChange={(next) => onOpenChange?.(next)} disablePointerDismissal={!dismissible}>
      {trigger ? <DialogPrimitive.Trigger render={trigger} /> : null}
      <DialogPrimitive.Portal>
        <DialogPrimitive.Backdrop data-testid="overlay-backdrop" className={cn("ui-scope fixed inset-0 z-100 bg-ui-scrim", FADE)} />
        <DialogPrimitive.Viewport className="ui-scope keyboard-frame fixed inset-0 z-100 flex items-center justify-center p-edge">
          <DialogPrimitive.Popup data-overlay-panel="" initialFocus={initialFocus ?? startFocus(bare)} {...naming(title, labelledBy, bare)} className={cn(OVERLAY_WINDOW, POP, "flex max-h-full w-[460px] max-w-full flex-col overflow-hidden", className)}>
            {labelledBy || bare ? null : (
              <div className={head ? "flex shrink-0 items-center gap-2 pt-3 pr-3 pb-3 pl-5" : "sr-only"}>
                <DialogPrimitive.Title className="min-w-0 flex-1 text-base font-semibold tracking-tight">{title}</DialogPrimitive.Title>
                {head ? <DialogPrimitive.Close render={<Button variant="ghost" size="icon-sm" aria-label={t("close")} />}><IconX stroke={1.75} /></DialogPrimitive.Close> : null}
              </div>
            )}
            <div className={cn("flex min-h-0 flex-col overflow-y-auto", !bare && "px-5 pb-5", !bare && !head && "pt-5")}>{children}</div>
          </DialogPrimitive.Popup>
        </DialogPrimitive.Viewport>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  );
}

export function Popover({ side = "top", align = "start", ...props }: OverlayProps & { side?: "top" | "bottom"; align?: "start" | "center" | "end" }) {
  const phone = usePhone();
  if (phone) return <Sheet {...props} />;
  const { title, hideTitle, trigger, open, onOpenChange, className, children } = props;
  return (
    <PopoverPrimitive.Root open={open} onOpenChange={(next) => onOpenChange?.(next)}>
      {trigger ? <PopoverPrimitive.Trigger render={trigger} /> : null}
      <PopoverPrimitive.Portal>
        <PopoverPrimitive.Positioner side={side} align={align} sideOffset={8} collisionPadding={8} className="z-100">
          <PopoverPrimitive.Popup className={cn(OVERLAY_WINDOW, POP, "max-h-(--available-height) w-[390px] max-w-(--available-width) origin-(--transform-origin) overflow-y-auto p-4", className)}>
            <PopoverPrimitive.Title className={hideTitle ? "sr-only" : "mb-3 text-sm font-medium"}>{title}</PopoverPrimitive.Title>
            {children}
          </PopoverPrimitive.Popup>
        </PopoverPrimitive.Positioner>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}
