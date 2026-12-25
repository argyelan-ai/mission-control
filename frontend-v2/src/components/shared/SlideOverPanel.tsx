"use client";

import { motion, AnimatePresence, useReducedMotion } from "framer-motion";
import { X } from "lucide-react";
import { useTranslations } from "next-intl";
import { cn } from "@/lib/utils";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import { useEscapeKey } from "@/hooks/useEscapeKey";

import { C, alpha } from "@/lib/colors";
interface SlideOverPanelProps {
  open: boolean;
  onClose: () => void;
  children: React.ReactNode;
  className?: string;
  title?: string;
  /** Width on md+ screens. Default: 420px */
  desktopWidth?: string;
  /**
   * Skip the built-in title/close header (Runtimes-Cockpit, PR 5): the
   * caller renders its own header (box name + mono facts + close button),
   * `title` still becomes the dialog's accessible name via `aria-label`.
   */
  hideHeader?: boolean;
}

/**
 * Slide-over detail panel:
 * - Mobile: full-screen overlay (slides in from bottom)
 * - Desktop (≥ md): fixed-width side panel (slides in from right)
 */
export function SlideOverPanel({
  open,
  onClose,
  children,
  className,
  title,
  desktopWidth = "420px",
  hideHeader = false,
}: SlideOverPanelProps) {
  const prefersReducedMotion = useReducedMotion();
  const t = useTranslations("common");

  // Review #440 finding 4 (06.09.2026): none of the five callers used the
  // existing hook — on iOS the background kept scrolling under the open
  // sheet. Locking here instead of in every caller fixes all five at once.
  useBodyScrollLock(open);

  useEscapeKey(onClose, open);

  return (
    <AnimatePresence>
      {open && (
        <>
          {/* Backdrop — only on mobile (md+ the panel sits beside content) */}
          <motion.div
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: prefersReducedMotion ? 0 : 0.2 }}
            className="fixed inset-0 z-40 md:hidden"
            style={{ backgroundColor: alpha(C.scrim, 0.6) }}
            onClick={onClose}
          />

          {/* Panel */}
          <motion.div
            role="dialog"
            aria-modal="true"
            aria-label={title}
            initial={prefersReducedMotion ? false : { opacity: 0, y: "100%" }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: "100%" }}
            // On md+: slide from right instead
            className={cn(
              "fixed z-50 flex flex-col overflow-hidden w-full",
              // Mobile: full-screen from bottom
              "inset-x-0 bottom-0 rounded-t-md max-h-[min(94dvh,calc(100dvh_-_var(--sheet-top-gap)))]",
              // Stands on the keyboard and shrinks with it (globals.css, phone only)
              "keyboard-lift",
              // Desktop: right side panel, full height, fixed width via --panel-w
              "md:inset-x-auto md:right-0 md:top-0 md:bottom-0 md:max-h-full md:rounded-none md:w-[var(--panel-w)]",
              className
            )}
            style={{
              "--panel-w": desktopWidth,
              backgroundColor: "var(--color-bg-elevated)",
              borderLeft: "1px solid var(--color-border)",
              boxShadow: `-8px 0 40px ${alpha(C.shadow, 0.5)}`,
            } as React.CSSProperties}
          >
            {/* Akzent-Kante oben — Signatur-Markierung */}
            <div className="md:hidden h-[2px] w-full shrink-0" style={{ backgroundColor: "var(--color-accent)" }} />

            {/* Mobile drag handle */}
            <div className="md:hidden flex justify-center pt-2.5 shrink-0">
              <div className="w-10 h-[3px]" style={{ backgroundColor: "var(--color-border-strong)" }} />
            </div>

            {/* Header with close button */}
            {title && !hideHeader && (
              <div
                className="flex items-center justify-between px-4 py-3 shrink-0"
                style={{ borderBottom: "1px solid var(--color-border-subtle)" }}
              >
                <span className="text-sm font-semibold" style={{ color: "var(--color-text-primary)" }}>
                  {title}
                </span>
                <button
                  onClick={onClose}
                  className="flex items-center justify-center min-h-touch min-w-touch rounded-sm transition-opacity hover:opacity-70 cursor-pointer"
                  style={{ color: "var(--color-text-muted)" }}
                  aria-label={t("close")}
                >
                  <X size={18} />
                </button>
              </div>
            )}

            <div className="flex-1 overflow-y-auto pb-safe">
              {children}
            </div>
          </motion.div>
        </>
      )}
    </AnimatePresence>
  );
}
