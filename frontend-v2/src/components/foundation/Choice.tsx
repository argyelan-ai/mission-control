"use client";

/**
 * Pick one of a few (`ChoiceGroup`) and on/off (`Switch`) in Style A.
 * Selection is neutral, never the accent. Arrow keys move through a group,
 * Space toggles a switch (Base UI).
 */

import type { ReactNode } from "react";
import { Radio } from "@base-ui/react/radio";
import { RadioGroup } from "@base-ui/react/radio-group";
import { Switch as SwitchPrimitive } from "@base-ui/react/switch";
import { cn } from "@/lib/utils";

export interface ChoiceItem {
  value: string;
  title: ReactNode;
  description?: ReactNode;
  disabled?: boolean;
}

export interface ChoiceGroupProps {
  items: ChoiceItem[];
  value: string;
  onValueChange: (value: string) => void;
  /** Accessible name of the group. */
  label: string;
  /** Rows with a dot, or short tiles side by side. */
  layout?: "rows" | "tiles";
  disabled?: boolean;
  className?: string;
}

export function ChoiceGroup({ items, value, onValueChange, label, layout = "rows", disabled, className }: ChoiceGroupProps) {
  const rows = layout === "rows";
  return (
    <RadioGroup
      aria-label={label}
      value={value}
      onValueChange={(v) => onValueChange(String(v))}
      disabled={disabled}
      className={cn("gap-1.5", rows ? "flex flex-col" : "grid grid-cols-[repeat(auto-fit,minmax(8rem,1fr))]", className)}
    >
      {items.map((item) => (
        <Radio.Root
          key={item.value}
          value={item.value}
          disabled={item.disabled}
          nativeButton
          render={<button type="button" />}
          className={cn(
            "group hairline transition-colors hover:bg-ui-muted/60 data-checked:border-ui-foreground/40 data-checked:bg-ui-muted data-disabled:pointer-events-none data-disabled:opacity-50 touch:min-h-11",
            rows
              ? cn("flex min-h-10 w-full gap-3 rounded-lg px-3 py-2 text-left touch:py-2.5", item.description ? "items-start" : "items-center")
              : "min-h-8 rounded-md px-2 text-sm text-ui-muted-foreground data-checked:text-ui-foreground",
          )}
        >
          {rows ? (
            <>
              <span className={cn("flex size-4 shrink-0 items-center justify-center rounded-full border border-ui-muted-foreground group-data-checked:border-ui-foreground group-data-checked:bg-ui-foreground", !!item.description && "mt-0.5")}>
                <Radio.Indicator className="size-1.5 rounded-full bg-ui-background" />
              </span>
              <span className="min-w-0 flex-1">
                <span className="block text-sm">{item.title}</span>
                {item.description ? <span className="mt-0.5 block text-xs leading-snug text-ui-muted-foreground">{item.description}</span> : null}
              </span>
            </>
          ) : (
            item.title
          )}
        </Radio.Root>
      ))}
    </RadioGroup>
  );
}

export interface SwitchProps {
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  /** Accessible name; the visible text usually stands left of the switch. */
  label: string;
  describedBy?: string;
  disabled?: boolean;
}

export function Switch({ checked, onCheckedChange, label, describedBy, disabled }: SwitchProps) {
  // The button is the finger target, the track inside keeps its drawn size.
  return (
    <SwitchPrimitive.Root
      aria-label={label}
      aria-describedby={describedBy}
      checked={checked}
      onCheckedChange={(next) => onCheckedChange(next)}
      disabled={disabled}
      nativeButton
      render={<button type="button" />}
      className="group inline-flex shrink-0 items-center justify-center rounded-full data-disabled:opacity-50 touch:min-h-11 touch:min-w-11"
    >
      <span className="flex h-[22px] w-[38px] items-center rounded-full bg-ui-muted transition-colors group-data-checked:bg-ui-foreground">
        <SwitchPrimitive.Thumb className="size-4 translate-x-[3px] rounded-full bg-ui-muted-foreground transition-[translate,background-color] data-checked:translate-x-[19px] data-checked:bg-ui-background" />
      </span>
    </SwitchPrimitive.Root>
  );
}
