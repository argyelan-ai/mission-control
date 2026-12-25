"use client";

/**
 * The phone's [+] beside the message field: a small menu with what can be added
 * to a message, and plan mode. The desktop has room for these in the row.
 */
import { useRef, useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconChevronRight, IconListCheck, IconPaperclip, IconPlus, IconSlash, IconX } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Switch } from "@/components/foundation/Choice";
import { Spinner } from "@/components/foundation/Indicators";
import { Popover } from "@/components/foundation/Overlay";
import type { Plan } from "./usePlan";

const STROKE = 1.75;
const ROW = "flex min-h-11 w-full items-center gap-3 rounded-lg px-3 text-left text-base text-ui-foreground";
const ICON = "size-5 shrink-0 text-ui-muted-foreground";

function Action({ icon, onClick, children }: { icon: ReactNode; onClick: () => void; children: ReactNode }) {
  return <button type="button" onClick={onClick} className={`${ROW} hover:bg-ui-muted focus-visible:bg-ui-muted`}>{icon}{children}</button>;
}

export interface ComposerMenuProps {
  /** Missing when the chat takes no files. */
  onAttach?: () => void;
  /** Puts the caret into the message field and opens the list of commands. */
  onCommands: () => void;
  plan: Plan | null;
}

export function ComposerMenu({ onAttach, onCommands, plan }: ComposerMenuProps) {
  const t = useTranslations("conversation");
  const [open, setOpen] = useState(false);
  /** The message field took the focus: closing must not take it away again. */
  const toField = useRef(false);
  return (
    <Popover
      small
      clear="[data-composer]"
      hideTitle
      title={t("composer.more")}
      open={open}
      onOpenChange={(next) => {
        if (next) toField.current = false;
        setOpen(next);
      }}
      finalFocus={() => !toField.current}
      className="p-1.5"
      trigger={<Button variant="ghost" size="icon" aria-label={t("composer.more")}><IconPlus aria-hidden stroke={STROKE} /></Button>}
    >
      {/* Both act within the tap itself: iOS opens neither the file picker nor
          the keyboard for anything that comes later. */}
      {onAttach ? <Action icon={<IconPaperclip aria-hidden className={ICON} stroke={STROKE} />} onClick={() => {
        onAttach();
        setOpen(false);
      }}>{t("composer.attachFile")}</Action> : null}
      <Action icon={<IconSlash aria-hidden className={ICON} stroke={STROKE} />} onClick={() => {
        toField.current = true;
        onCommands();
        setOpen(false);
      }}><span className="flex-1">{t("commands.label")}</span><IconChevronRight aria-hidden className="size-4 shrink-0 text-ui-muted-foreground" stroke={STROKE} /></Action>
      {plan ? (
        <>
          <div aria-hidden className="mx-3 my-1.5 hairline-b" />
          <div className={ROW}>
            <IconListCheck aria-hidden className={ICON} stroke={STROKE} />
            <span className="flex-1">{t("composer.planFirst")}</span>
            {plan.asking ? <Spinner className="size-3" /> : null}
            <Switch label={t("composer.planFirst")} checked={plan.on} disabled={plan.disabled} onCheckedChange={plan.toggle} />
          </div>
        </>
      ) : null}
    </Popover>
  );
}

/** Beside [+] while plan mode is on: what is on is never hidden in a menu. */
export function PlanPill({ plan }: { plan: Plan }) {
  const t = useTranslations("conversation.composer");
  const modes = useTranslations("chat.mode");
  return (
    <Button variant="secondary" size="sm" className="rounded-full" aria-label={t("planEnd")} disabled={plan.disabled} onClick={plan.toggle}>
      {modes("plan")}
      {plan.asking ? <Spinner className="size-3" /> : <IconX aria-hidden className="size-3.5" stroke={STROKE} />}
    </Button>
  );
}
