"use client";

/**
 * The box above the field that a `/` or an `@` opens: one labelled listbox,
 * the chosen row kept in sight, and rows that leave the focus in the field.
 */
import { useEffect, useRef, type ReactNode } from "react";
import { cn } from "@/lib/utils";

export interface MentionListProps {
  id: string;
  label: string;
  /** Index of the highlighted row. */
  active: number;
  /** How many rows: a changed list scrolls the chosen one into sight again. */
  count: number;
  children: ReactNode;
}

export function MentionList({ id, label, active, count, children }: MentionListProps) {
  const list = useRef<HTMLDivElement>(null);
  // Arrow keys may lead below the edge: the chosen row stays in sight.
  useEffect(() => {
    list.current?.querySelector("[aria-selected=true]")?.scrollIntoView?.({ block: "nearest" });
  }, [active, count]);
  return (
    <div
      ref={list}
      id={id}
      role="listbox"
      aria-label={label}
      className="flex max-h-[40dvh] w-full flex-col overflow-y-auto hairline-b bg-ui-card p-1"
    >
      {children}
    </div>
  );
}

/** What the list says instead of rows: searching, no match, none at all, error. */
export function MentionNote({ children }: { children: ReactNode }) {
  return (
    <p role="status" className="px-2 py-1.5 text-xs text-ui-muted-foreground">
      {children}
    </p>
  );
}

export interface MentionRowProps {
  id: string;
  selected: boolean;
  onHover: () => void;
  onSelect: () => void;
  children: ReactNode;
}

/** One row of the list. The field keeps the focus, with it the caret and the
 *  phone's keyboard: a press must not take it. */
export function MentionRow({ id, selected, onHover, onSelect, children }: MentionRowProps) {
  return (
    <button
      id={id}
      type="button"
      role="option"
      aria-selected={selected}
      onMouseDown={(e) => e.preventDefault()}
      onMouseEnter={onHover}
      onClick={onSelect}
      className={cn(
        "flex min-h-9 w-full min-w-0 touch:min-h-11 shrink-0 cursor-pointer items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs",
        selected ? "bg-ui-muted" : "hover:bg-ui-secondary",
      )}
    >
      {children}
    </button>
  );
}
