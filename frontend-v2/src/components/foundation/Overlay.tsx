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

function subscribePhone(fn: () => void) {
  const query = window.matchMedia?.(PHONE);
  query?.addEventListener("change", fn);
  return () => query?.removeEventListener("change", fn);
}

export function usePhone(): boolean {
  return useSyncExternalStore(subscribePhone, () => !!window.matchMedia?.(PHONE).matches, () => false);
}

export interface OverlayProps {
  /** Always announced; `hideTitle` when the content carries its own heading. */
  title: string;
  hideTitle?: boolean;
  /** The element that opens it. Leave out and drive `open` instead. */
  trigger?: ReactElement;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  className?: string;
  /** Dialog and sheet: the element that gets the focus on opening (a field). */
  initialFocus?: RefObject<HTMLElement | null>;
  children: ReactNode;
}

const FADE = "transition-opacity duration-200 data-starting-style:opacity-0 data-ending-style:opacity-0";
const POP = "transition-[opacity,scale] duration-150 ease-[cubic-bezier(0.23,1,0.32,1)] data-starting-style:scale-[0.98] data-starting-style:opacity-0 data-ending-style:scale-[0.98] data-ending-style:opacity-0";
const PANEL = "ui-scope ui-focus-none hairline bg-ui-popover";

// On a phone the viewport carries `keyboard-frame` (globals.css): it then
// covers only the part above the keyboard, and the panel inside is bounded by
// it (`max-h-full`, `100%`) instead of the full window height.
function Sheet({ title, hideTitle, trigger, open, onOpenChange, className, initialFocus, children }: OverlayProps) {
  const t = useTranslations("common");
  return (
    <DrawerPrimitive.Root open={open} onOpenChange={(next) => onOpenChange?.(next)}>
      {trigger ? <DrawerPrimitive.Trigger render={trigger} /> : null}
      <DrawerPrimitive.Portal>
        <DrawerPrimitive.Backdrop className={cn("ui-scope fixed inset-0 z-100 bg-ui-scrim", FADE)} />
        <DrawerPrimitive.Viewport className="ui-scope keyboard-frame fixed inset-0 z-100 flex items-end">
          <DrawerPrimitive.Popup
            initialFocus={initialFocus}
            className={cn(
              PANEL,
              "flex max-h-[calc(100%_-_max(52px,var(--sheet-top-gap)))] w-full translate-y-(--drawer-swipe-movement-y) flex-col rounded-t-2xl border-x-0 border-b-0 px-safe pb-safe",
              "transition-transform duration-300 ease-[cubic-bezier(0.32,0.72,0,1)] data-starting-style:translate-y-full data-ending-style:translate-y-full data-swiping:duration-0 data-swiping:select-none",
            )}
          >
            <div aria-hidden className="mx-auto mt-2 mb-1 h-1 w-9 shrink-0 rounded-full bg-ui-muted-foreground/35" />
            <div className={hideTitle ? "sr-only" : "flex h-12 shrink-0 items-center pr-1 pl-5"}>
              <DrawerPrimitive.Title className="min-w-0 flex-1 truncate text-base font-semibold tracking-tight">{title}</DrawerPrimitive.Title>
              {hideTitle ? null : <DrawerPrimitive.Close render={<Button variant="ghost" size="icon" aria-label={t("close")} />}><IconX stroke={1.75} /></DrawerPrimitive.Close>}
            </div>
            <DrawerPrimitive.Content className={cn("min-h-0 overflow-y-auto overscroll-contain px-5 pt-1 pb-3", className)}>{children}</DrawerPrimitive.Content>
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
  const { title, hideTitle, trigger, open, onOpenChange, className, initialFocus, children } = props;
  return (
    <DialogPrimitive.Root open={open} onOpenChange={(next) => onOpenChange?.(next)}>
      {trigger ? <DialogPrimitive.Trigger render={trigger} /> : null}
      <DialogPrimitive.Portal>
        <DialogPrimitive.Backdrop className={cn("ui-scope fixed inset-0 z-100 bg-ui-scrim", FADE)} />
        <DialogPrimitive.Viewport className="ui-scope keyboard-frame fixed inset-0 z-100 flex items-center justify-center p-edge">
          <DialogPrimitive.Popup initialFocus={initialFocus} className={cn(PANEL, POP, "flex max-h-full w-[460px] max-w-full flex-col overflow-hidden rounded-xl", className)}>
            <div className={hideTitle ? "sr-only" : "flex shrink-0 items-center gap-2 pt-3 pr-3 pb-3 pl-5"}>
              <DialogPrimitive.Title className="min-w-0 flex-1 text-base font-semibold tracking-tight">{title}</DialogPrimitive.Title>
              {hideTitle ? null : <DialogPrimitive.Close render={<Button variant="ghost" size="icon-sm" aria-label={t("close")} />}><IconX stroke={1.75} /></DialogPrimitive.Close>}
            </div>
            <div className={cn("min-h-0 overflow-y-auto px-5 pb-5", hideTitle && "pt-5")}>{children}</div>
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
          <PopoverPrimitive.Popup className={cn(PANEL, POP, "max-h-(--available-height) w-[390px] max-w-(--available-width) origin-(--transform-origin) overflow-y-auto rounded-xl p-4", className)}>
            <PopoverPrimitive.Title className={hideTitle ? "sr-only" : "mb-3 text-sm font-medium"}>{title}</PopoverPrimitive.Title>
            {children}
          </PopoverPrimitive.Popup>
        </PopoverPrimitive.Positioner>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  );
}
