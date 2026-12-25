"use client";

import { Dialog, usePhone } from "@/components/foundation/Overlay";
import { cn } from "@/lib/utils";

interface ResponsiveModalProps {
  open: boolean;
  onClose: () => void;
  children: React.ReactNode;
  /** Desktop window only (its width, e.g. `sm:max-w-md` or `lg:max-w-[980px]`,
   *  narrower or wider than the 680 px default); the phone sheet is full width. */
  className?: string;
  "aria-label"?: string;
  "aria-labelledby"?: string;
  /**
   * Close on a click next to the dialog (default true). Form dialogs pass
   * false so a stray click cannot discard what the operator typed; Esc and
   * the dialog's own Close/Cancel still work.
   */
  dismissOnOutside?: boolean;
}

/**
 * The shell of the older modals, now the foundation `Dialog` (operator
 * 2026-12-25: the windows fit the whole picture): a sheet from the bottom on
 * the phone, a centred window on the desktop, the same surface, edge, shadow
 * and motion as every other window. The content brings its own heading
 * (`aria-labelledby`) or is named by `aria-label`, and its own spacing.
 */
export function ResponsiveModal({
  open,
  onClose,
  children,
  className,
  "aria-label": ariaLabel,
  "aria-labelledby": ariaLabelledBy,
  dismissOnOutside = true,
}: ResponsiveModalProps) {
  const phone = usePhone();
  return (
    <Dialog
      title={ariaLabel ?? ""}
      labelledBy={ariaLabelledBy}
      bare
      dismissible={dismissOnOutside}
      open={open}
      onOpenChange={(next) => !next && onClose()}
      // Full width up to 680 px; a caller's max-width wins (cn merges it).
      className={phone ? undefined : cn("w-full max-w-[680px]", className)}
    >
      {children}
    </Dialog>
  );
}
