"use client";

/**
 * ConfirmDialog / PromptDialog — the v3 replacement for every browser-native
 * `confirm()` / `prompt()` (panel register rule 3). Small centered dialog on
 * all viewports (per M12), B2 chrome: accent top edge, mono micro-labels,
 * ghost cancel + danger/primary confirm key, backdrop without blur.
 *
 * Usage: keep an `open` state at the call site, render
 *   <ConfirmDialog open={!!x} title="Delete job" body={…} danger
 *     onConfirm={…} onCancel={…} />
 * PromptDialog adds a single text input (replaces `prompt()`).
 */

import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { createPortal } from "react-dom";
import { motion, AnimatePresence } from "framer-motion";
import { AlertTriangle, X } from "lucide-react";
import { C, alpha } from "@/lib/colors";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import { useEscapeKey } from "@/hooks/useEscapeKey";

interface BaseProps {
  open: boolean;
  /** Mono micro-label above the title (defaults to "Confirm"). */
  kicker?: string;
  title: string;
  body?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  /** danger (default) = red key; false = primary accent key. */
  danger?: boolean;
  loading?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

function DialogShell({
  open,
  kicker,
  title,
  body,
  confirmLabel,
  cancelLabel,
  danger = true,
  loading = false,
  onConfirm,
  onCancel,
  children,
  confirmDisabled,
}: BaseProps & { children?: React.ReactNode; confirmDisabled?: boolean }) {
  const t = useTranslations("common");
  const kickerText = kicker ?? t("confirm");
  const confirmText = confirmLabel ?? t("confirm");
  const cancelText = cancelLabel ?? t("cancel");
  useBodyScrollLock(open);

  // A parent may open this dialog from its own keydown handler (Esc on a
  // filled form = "Discard draft?"). The browser can commit that update and
  // run the effects below while the same keydown is still on its way to
  // window, so the Esc listener would see the opening Esc and cancel at
  // once. Remember the event being dispatched when the dialog opened (only
  // on the open transition — onCancel is often a new function per render)
  // and ignore it.
  const openingEventRef = useRef<Event | undefined>(undefined);
  useEffect(() => {
    openingEventRef.current = open ? window.event : undefined;
  }, [open]);

  // useEscapeKey binds once per open phase and always calls the latest
  // handler — a per-render onCancel must not re-bind the listener mid-press.
  useEscapeKey((e) => {
    if (e === openingEventRef.current) return;
    if (!loading) onCancel();
  }, open);

  const accent = danger ? C.error : C.accent;

  // Rendered into document.body: a caller inside a clipped or masked
  // container (the chat list fades its bottom edge with mask-image) would
  // otherwise cut the dialog to an invisible box.
  if (typeof document === "undefined") return null;
  return createPortal(
    <AnimatePresence>
      {open && (
        <motion.div
          initial={{ opacity: 0 }}
          animate={{ opacity: 1 }}
          exit={{ opacity: 0 }}
          transition={{ duration: 0.12 }}
          className="keyboard-frame fixed inset-0 z-[100] flex items-center justify-center px-4 py-4"
          style={{ background: alpha(C.scrim, 0.8) }}
          onClick={() => !loading && onCancel()}
        >
          <motion.div
            initial={{ opacity: 0, y: 12, scale: 0.97 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: 8, scale: 0.98 }}
            transition={{ type: "spring", stiffness: 300, damping: 26 }}
            className="w-full max-w-md max-h-full rounded-md flex flex-col overflow-hidden"
            style={{
              background: "var(--color-bg-elevated)",
              border: "1px solid var(--color-border)",
              boxShadow: "var(--shadow-elevated)",
            }}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-label={title}
          >
            {/* v3 modal signature: 2px accent top edge */}
            <div className="h-[2px] w-full shrink-0" style={{ background: danger ? C.error : C.accent }} />

            <div className="flex shrink-0 items-start justify-between gap-3 px-5 pt-4 pb-3">
              <div className="flex items-center gap-3 min-w-0">
                {danger && (
                  <span
                    className="shrink-0 w-8 h-8 rounded-sm flex items-center justify-center"
                    style={{ background: alpha(C.error, 0.1), border: `1px solid ${alpha(C.error, 0.25)}` }}
                  >
                    <AlertTriangle size={15} style={{ color: C.error }} />
                  </span>
                )}
                <div className="min-w-0">
                  <div className="label-sys label-sys--dim">{kickerText}</div>
                  <div
                    className="truncate text-[15px] font-semibold"
                    style={{ color: C.textPrimary }}
                    title={title}
                  >
                    {title}
                  </div>
                </div>
              </div>
              <button
                type="button"
                onClick={onCancel}
                disabled={loading}
                aria-label={t("cancel")}
                className="shrink-0 rounded-sm p-1 transition-colors hover:bg-[var(--color-bg-hover)] cursor-pointer disabled:opacity-40"
                style={{ color: C.textMuted }}
              >
                <X size={14} />
              </button>
            </div>

            {(body || children) && (
              <div className="min-h-0 overflow-y-auto px-5 pb-4 space-y-3 text-[13px] leading-relaxed" style={{ color: C.textSecondary }}>
                {body && <div>{body}</div>}
                {children}
              </div>
            )}

            <div
              className="flex shrink-0 items-center justify-end gap-2 px-5 py-3"
              style={{ borderTop: "1px solid var(--color-border-subtle)" }}
            >
              <button
                type="button"
                onClick={onCancel}
                disabled={loading}
                className="rounded-md px-3 py-2 text-sm font-medium transition-colors cursor-pointer disabled:opacity-50"
                style={{
                  background: "transparent",
                  border: "1px solid var(--color-border)",
                  color: C.textSecondary,
                }}
              >
                {cancelText}
              </button>
              <button
                type="button"
                onClick={onConfirm}
                disabled={loading || confirmDisabled}
                className="rounded-md px-3 py-2 text-sm font-medium transition-colors cursor-pointer disabled:opacity-50 flex items-center gap-1.5"
                style={
                  danger
                    ? { background: alpha(C.error, 0.1), border: `1px solid ${alpha(C.error, 0.45)}`, color: C.error }
                    : { background: C.accentSubtle, border: `1px solid ${C.borderAccent}`, color: C.accent }
                }
              >
                {loading && (
                  <span
                    className="inline-block w-3 h-3 rounded-full border-[1.5px] border-t-transparent animate-spin"
                    style={{ borderColor: accent, borderTopColor: "transparent" }}
                  />
                )}
                {confirmText}
              </button>
            </div>
          </motion.div>
        </motion.div>
      )}
    </AnimatePresence>,
    document.body,
  );
}

export function ConfirmDialog(props: BaseProps) {
  return <DialogShell {...props} />;
}

interface PromptDialogProps extends Omit<BaseProps, "onConfirm"> {
  inputLabel: string;
  placeholder?: string;
  defaultValue?: string;
  /** Return an error string to block submit, or null/undefined when valid. */
  validate?: (value: string) => string | null | undefined;
  onConfirm: (value: string) => void;
}

export function PromptDialog({
  inputLabel,
  placeholder,
  defaultValue = "",
  validate,
  onConfirm,
  open,
  ...rest
}: PromptDialogProps) {
  const [value, setValue] = useState(defaultValue);
  const [error, setError] = useState<string | null>(null);

  // Reset the field every time the dialog opens with a fresh defaultValue.
  useEffect(() => {
    if (open) {
      setValue(defaultValue);
      setError(null);
    }
  }, [open, defaultValue]);

  const submit = () => {
    const err = validate?.(value) ?? null;
    if (err) {
      setError(err);
      return;
    }
    onConfirm(value.trim());
  };

  return (
    <DialogShell
      {...rest}
      open={open}
      onConfirm={submit}
      confirmDisabled={rest.loading || value.trim().length === 0}
    >
      <div>
        <label className="label-sys label-sys--dim block mb-1.5">{inputLabel}</label>
        <input
          value={value}
          onChange={(e) => {
            setValue(e.target.value);
            setError(null);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter") submit();
          }}
          placeholder={placeholder}
          // Never a person's name or a login: no contact or password autofill.
          name="prompt-value"
          autoComplete="off"
          autoFocus
          className="w-full px-2.5 py-2 rounded-md text-xs outline-none"
          style={{
            backgroundColor: "var(--color-bg-surface)",
            color: C.textPrimary,
            border: `1px solid ${error ? C.error : C.border}`,
          }}
        />
        {error && (
          <div className="mt-1.5 text-[11px]" style={{ color: C.error }}>
            {error}
          </div>
        )}
      </div>
    </DialogShell>
  );
}
