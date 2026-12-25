"use client";

/**
 * ConfirmDialog / PromptDialog — the replacement for every browser-native
 * `confirm()` / `prompt()` (panel register rule 3). Built on the foundation
 * `Dialog` (operator 2026-12-25: the windows fit the whole picture): a sheet
 * from the bottom on the phone, a centred window on the desktop, one title,
 * a quiet Cancel and one main button. The red button is only for what
 * destroys something for good (`danger`); everything else gets bone.
 *
 * Usage: keep an `open` state at the call site, render
 *   <ConfirmDialog open={!!x} title="Delete job" body={…} danger
 *     onConfirm={…} onCancel={…} />
 * PromptDialog adds a single text input (replaces `prompt()`).
 */

import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { Input } from "@/components/foundation/Input";
import { Dialog } from "@/components/foundation/Overlay";

interface BaseProps {
  open: boolean;
  /** Kept for callers; no longer shown (one title per window). */
  kicker?: string;
  title: string;
  body?: React.ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  /** danger (default) = red key for what destroys something; false = bone key. */
  danger?: boolean;
  loading?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

function DialogShell({
  open,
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
  form,
}: BaseProps & { children?: React.ReactNode; confirmDisabled?: boolean; form?: string }) {
  const t = useTranslations("common");
  // Without a field the focus goes to the text, not to a button: Enter must
  // not confirm (or cancel) by accident, and a Cmd+Enter meant for a form
  // behind stays harmless. Esc cancels; Tab reaches the buttons.
  const text = useRef<HTMLDivElement>(null);
  return (
    <Dialog title={title} open={open} locked={loading} onOpenChange={(next) => !next && onCancel()} initialFocus={form ? undefined : text}>
      <div ref={text} tabIndex={-1} className="ui-focus-none flex flex-col gap-3 text-sm text-ui-muted-foreground outline-none">
        {body && <div>{body}</div>}
        {children}
      </div>
      <div className="mt-5 grid grid-cols-2 gap-2 md:flex md:justify-end">
        <Button type="button" variant="ghost" onClick={onCancel} disabled={loading}>{cancelLabel ?? t("cancel")}</Button>
        <Button
          type={form ? "submit" : "button"}
          form={form}
          variant={danger ? "destructive" : "primary"}
          onClick={form ? undefined : onConfirm}
          disabled={loading || confirmDisabled}
        >
          {loading ? <Spinner /> : null}
          {confirmLabel ?? t("confirm")}
        </Button>
      </div>
    </Dialog>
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
  const id = useId();
  const [value, setValue] = useState(defaultValue);
  const [error, setError] = useState<string | null>(null);

  // Reset the field every time the dialog opens with a fresh defaultValue.
  useEffect(() => {
    if (open) {
      setValue(defaultValue);
      setError(null);
    }
  }, [open, defaultValue]);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    // Enter submits the form even when the button is disabled: empty and busy block here too.
    if (rest.loading || value.trim().length === 0) return;
    const err = validate?.(value) ?? null;
    if (err) {
      setError(err);
      return;
    }
    onConfirm(value.trim());
  };

  return (
    <DialogShell {...rest} open={open} onConfirm={() => {}} form={`${id}-form`} confirmDisabled={rest.loading || value.trim().length === 0}>
      <form id={`${id}-form`} onSubmit={submit} autoComplete="off" className="flex flex-col gap-1.5 pt-1">
        <label htmlFor={`${id}-field`} className="text-sm text-ui-muted-foreground">{inputLabel}</label>
        <Input
          id={`${id}-field`}
          // Never a person's name or a login: no contact or password autofill.
          name="prompt-value"
          autoComplete="off"
          enterKeyHint="done"
          autoFocus
          value={value}
          placeholder={placeholder}
          aria-invalid={error ? true : undefined}
          onChange={(e) => {
            setValue(e.target.value);
            setError(null);
          }}
        />
        {error ? <p className="text-sm text-ui-destructive">{error}</p> : null}
      </form>
    </DialogShell>
  );
}
