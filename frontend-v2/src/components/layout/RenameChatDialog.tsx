"use client";

/**
 * Rename window of the chat list, Style A: on the phone a sheet from the
 * bottom, on the desktop a centred dialog (foundation `Dialog`). One title,
 * the field starts with the current name and selected, Enter or Save saves.
 * The foundation overlay keeps it above the phone keyboard (`keyboard-frame`).
 *
 * The field must not look like a person's name or a login to the browser:
 * the old one, labelled "Name", made iOS offer "AutoFill Contact". Its name,
 * id and accessible name hold neither "name" nor "title" (Safari's contact
 * guess reads them, and "title" can stand for a job title), autocomplete is
 * off, and password managers are told to skip it.
 */

import { useEffect, useRef, useState, type FormEvent } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Input } from "@/components/foundation/Input";
import { Dialog } from "@/components/foundation/Overlay";

export interface RenameChatDialogProps {
  open: boolean;
  /** The current name; empty for a chat without its own. */
  value: string;
  placeholder?: string;
  /** An error text blocks saving. */
  validate: (value: string) => string | null;
  onSave: (value: string) => void;
  onClose: () => void;
}

export function RenameChatDialog({ open, value, placeholder, validate, onSave, onClose }: RenameChatDialogProps) {
  const t = useTranslations("cockpit");
  const field = useRef<HTMLInputElement>(null);
  const selected = useRef(false);
  const [text, setText] = useState(value);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setText(value);
    setError(null);
    selected.current = false;
  }, [open, value]);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const problem = validate(text);
    if (problem) return setError(problem);
    onSave(text.trim());
  };

  return (
    <Dialog title={t("chatRowRenameTitle")} open={open} onOpenChange={(next) => !next && onClose()} initialFocus={field}>
      <form onSubmit={submit} autoComplete="off" className="flex flex-col gap-3 pt-1">
        <Input
          ref={field}
          name="chat-label"
          aria-label={t("chatRowRenameField")}
          autoComplete="off"
          enterKeyHint="done"
          data-1p-ignore=""
          data-lpignore="true"
          value={text}
          placeholder={placeholder}
          aria-invalid={error ? true : undefined}
          onFocus={(e) => {
            // Select the whole name once per opening, not on every tap.
            if (selected.current) return;
            selected.current = true;
            e.currentTarget.setSelectionRange(0, e.currentTarget.value.length);
          }}
          onChange={(e) => {
            setText(e.target.value);
            setError(null);
          }}
        />
        {error ? <p className="text-sm text-ui-destructive">{error}</p> : null}
        <div className="grid grid-cols-2 gap-2 md:flex md:justify-end">
          <Button type="button" variant="ghost" onClick={onClose}>{t("chatRowCancel")}</Button>
          <Button type="submit" variant="primary" disabled={text.trim().length === 0}>{t("chatRowRenameSave")}</Button>
        </div>
      </form>
    </Dialog>
  );
}
